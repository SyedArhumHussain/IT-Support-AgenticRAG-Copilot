"""Builds the workflow. FastAPI, LangGraph Studio and the tests all use `graph` from here.

Compiling makes no network calls and needs no keys; clients are created on first use.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from it_copilot.rag import nodes
from it_copilot.rag.state import GraphInput, GraphState


def build_graph() -> CompiledStateGraph:
    workflow = StateGraph(GraphState, input_schema=GraphInput)

    # route_question chooses its next node with Command(goto=...).
    workflow.add_node(
        "route_question", nodes.route_question, destinations=("direct_answer", "retrieve_kb")
    )
    workflow.add_node("direct_answer", nodes.direct_answer)
    workflow.add_node("retrieve_kb", nodes.retrieve_kb)
    workflow.add_node("grade_kb", nodes.grade_kb)
    workflow.add_node("generate_from_kb", nodes.generate_from_kb)
    workflow.add_node("search_web", nodes.search_web)
    workflow.add_node("grade_web", nodes.grade_web)
    workflow.add_node("generate_from_web", nodes.generate_from_web)
    workflow.add_node("rewrite_query", nodes.rewrite_query)
    workflow.add_node("insufficient", nodes.insufficient)

    workflow.add_edge(START, "route_question")
    workflow.add_edge("retrieve_kb", "grade_kb")
    workflow.add_conditional_edges(
        "grade_kb",
        nodes.route_after_kb_grade,
        ["generate_from_kb", "search_web", "rewrite_query", "insufficient"],
    )
    workflow.add_edge("search_web", "grade_web")
    workflow.add_conditional_edges(
        "grade_web",
        nodes.route_after_web_grade,
        ["generate_from_web", "rewrite_query", "insufficient"],
    )
    workflow.add_edge("rewrite_query", "retrieve_kb")
    for final in ("direct_answer", "generate_from_kb", "generate_from_web", "insufficient"):
        workflow.add_edge(final, END)

    return workflow.compile()


graph = build_graph()
