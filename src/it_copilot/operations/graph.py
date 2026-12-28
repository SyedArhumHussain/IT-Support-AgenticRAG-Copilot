"""Builds the operations workflow. Separate from the RAG graph, which it does not use.

`graph` has no checkpointer: LangGraph Studio adds its own, and the worker compiles a copy
with the PostgreSQL one. Building it makes no network calls.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from it_copilot.operations import nodes
from it_copilot.operations.state import OperationsInput, OperationsState


def build_graph(checkpointer: Any = None) -> CompiledStateGraph:
    workflow = StateGraph(OperationsState, input_schema=OperationsInput)
    for function in (
        nodes.receive_ticket,
        nodes.investigate,
        nodes.request_information,
        nodes.analyze_response,
        nodes.propose_action,
        nodes.risk_assessment,
        nodes.human_approval,
        nodes.execute_action,
        nodes.verify_result,
        nodes.resolve,
        nodes.escalate,
    ):
        workflow.add_node(function.__name__, function)

    workflow.add_edge(START, "receive_ticket")
    workflow.add_edge("receive_ticket", "investigate")
    workflow.add_conditional_edges(
        "investigate",
        nodes.after_investigate,
        ["request_information", "propose_action", "escalate"],
    )
    workflow.add_edge("request_information", "analyze_response")
    workflow.add_edge("analyze_response", "investigate")
    workflow.add_conditional_edges(
        "propose_action", nodes.after_propose, ["risk_assessment", "escalate"]
    )
    workflow.add_conditional_edges(
        "risk_assessment", nodes.after_risk, ["human_approval", "escalate"]
    )
    workflow.add_conditional_edges(
        "human_approval",
        nodes.after_approval,
        {
            "execute_action": "execute_action",
            "investigate": "investigate",
            "escalate": "escalate",
            "end": END,
        },
    )
    workflow.add_conditional_edges(
        "execute_action", nodes.after_execute, ["verify_result", "escalate"]
    )
    workflow.add_conditional_edges(
        "verify_result", nodes.after_verify, ["resolve", "investigate", "escalate"]
    )
    workflow.add_edge("resolve", END)
    workflow.add_edge("escalate", END)
    return workflow.compile(checkpointer=checkpointer)


graph = build_graph()
