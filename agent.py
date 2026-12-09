"""
agent.py — Main orchestrator agent for the Conditions Evaluator.

Entry point referenced by langgraph.json:
    "conditions-evaluator": "./agent.py:make_graph"

Architecture (mirrors the predicted-conditions engine):
- Single ReAct agent loop using LangGraph StateGraph (orchestrator <-> tools).
- Dynamic tool scoping: only the current step's tools (+ general tools) are
  bound before each LLM invocation.
- Dynamic plan injection: the current step's plan markdown is injected as a
  transient system message (not persisted in history).
- Message summarization: completed-step messages are compressed into a compact
  summary before each LLM call, keeping only the current step in full detail.

Purpose: given loan CONDITIONS and uploaded EVIDENCE documents, evaluate whether
each condition is Fulfilled / Partially Fulfilled / Unfulfilled / Needs Review.
"""

from __future__ import annotations

import os
from typing import Annotated, Any, Literal

from typing_extensions import NotRequired, TypedDict

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt.tool_node import ToolNode

from step_loader import load_system_prompt, resolve_plan_for_step, resolve_tools_for_step
from tools import ALL_TOOLS


# ---------------------------------------------------------------------------
# Custom reducers
# ---------------------------------------------------------------------------


def _merge_dicts(old: dict | None, new: dict | None) -> dict:
    if old is None:
        old = {}
    if new is None:
        return old
    merged = dict(old)
    for k, v in new.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            merged[k] = _merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


def _append_list(old: list | None, new: list | None) -> list:
    return (old or []) + (new or [])


def _last_value(old: Any, new: Any) -> Any:  # noqa: ARG001
    return new


# ---------------------------------------------------------------------------
# State schema
# ---------------------------------------------------------------------------


class EvaluatorState(TypedDict, total=False):
    # ---- Input fields ----
    conditions_json: str       # Raw JSON list of conditions to evaluate (Encompass shape)
    documents_json: str        # Rack & stack (R&S) manifest — documents the borrower submitted (incl. OCR)
    loan_file_xml: Any         # Loan scenario object or JSON string (legacy MISMO XML still accepted)
    eligibility_json: Any      # Eligibility engine output (optional)
    borrower: Any              # Primary borrower identity (dict {first_name,last_name} or name string) — optional
    coborrower: Any            # Co-borrower identity (dict/string); empty/absent ⇒ single-party loan — optional
    env: str                   # "Test" | "Prod"

    # ---- Message history ----
    messages: Annotated[list[BaseMessage], add_messages]

    # ---- Internal fields ----
    eval_scenario: Annotated[NotRequired[dict], _merge_dicts]
    conditions: Annotated[NotRequired[list], _last_value]
    evidence: Annotated[NotRequired[list], _last_value]
    parties: Annotated[NotRequired[list], _last_value]
    candidate_map: Annotated[NotRequired[dict], _merge_dicts]
    module_outputs: Annotated[NotRequired[dict], _merge_dicts]
    todos: Annotated[NotRequired[list], _append_list]
    current_step: Annotated[NotRequired[str], _last_value]
    step_reports: Annotated[NotRequired[dict], _merge_dicts]
    final_output: Annotated[NotRequired[dict], _last_value]
    dev_mode: NotRequired[dict]


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------

# OpenRouter's Anthropic-compatible root. The SDK appends /v1/messages, so the
# base must not already end in /v1.
_OPENROUTER_API_URL = "https://openrouter.ai/api"
_DEFAULT_MODEL = "anthropic/claude-opus-4.5"

# Anthropic API ids the rest of the repo already uses, mapped to OpenRouter slugs.
_OPENROUTER_MODEL_IDS = {
    "claude-opus-4-5": "anthropic/claude-opus-4.5",
    "claude-sonnet-4-5": "anthropic/claude-sonnet-4.5",
    "claude-sonnet-4-5-20250929": "anthropic/claude-sonnet-4.5",
}

_SYSTEM_PROMPT = load_system_prompt()


def _openrouter_model_id() -> str:
    """Model slug OpenRouter expects (provider/model, not the bare Anthropic id)."""
    explicit = os.environ.get("OPENROUTER_MODEL", "").strip()
    if explicit:
        return explicit
    raw = os.environ.get("ANTHROPIC_MODEL", "").strip() or _DEFAULT_MODEL
    if "/" in raw:
        return raw
    return _OPENROUTER_MODEL_IDS.get(raw, f"anthropic/{raw}")


def _build_llm() -> ChatAnthropic:
    """ChatAnthropic pointed at OpenRouter, still using Anthropic tool and thinking blocks.

    Requests are pinned to Anthropic and refuse providers that store prompt data.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "OPENROUTER_API_KEY is required. Model calls go through OpenRouter."
        )
    model = _openrouter_model_id()
    kwargs: dict = {
        "model": model,
        "max_tokens": 16384,
        "max_retries": 0,
        "anthropic_api_key": api_key,
        "anthropic_api_url": _OPENROUTER_API_URL,
        "model_kwargs": {
            "extra_body": {
                "provider": {
                    "only": ["anthropic"],
                    "allow_fallbacks": False,
                    "data_collection": "deny",
                }
            }
        },
    }
    if "opus" in model:
        kwargs["thinking"] = {"type": "enabled", "budget_tokens": 8192}
    return ChatAnthropic(**kwargs)


_llm = _build_llm()


# ---------------------------------------------------------------------------
# Default initial prompt (used when caller sends only data, no messages)
# ---------------------------------------------------------------------------

_DEFAULT_INITIAL_PROMPT = (
    "Execute the FULL Conditions Evaluation workflow from STEP_00 through STEP_07.\n\n"
    "You MUST complete ALL steps in sequence. Do NOT stop after a single step.\n"
    "Do NOT output a summary between steps — just call the tools, then call "
    "save_step_report to advance.\n"
    "write_todo only records status; it does NO work. Always actually CALL each "
    "step's tools before marking todos completed or saving the step report. In "
    "particular STEP_00 must really call parse_conditions, parse_documents, and "
    "build_eval_scenario (the STEP_00 report is rejected otherwise).\n\n"
    "Step sequence:\n"
    "  STEP_00: parse_conditions, parse_documents, build_eval_scenario\n"
    "  STEP_01: deterministic_candidate_match, get_document_ocr, store_candidate_matches\n"
    "  STEP_02: get_conditions_to_evaluate('income'), store_income_evaluations\n"
    "  STEP_03: get_conditions_to_evaluate('assets'), store_assets_evaluations\n"
    "  STEP_04: get_conditions_to_evaluate('credit'), store_credit_evaluations\n"
    "  STEP_05: get_conditions_to_evaluate('property'), store_property_evaluations\n"
    "  STEP_06: get_conditions_to_evaluate('other'), store_other_evaluations\n"
    "  STEP_07: merge_evaluations, generate_final_output\n\n"
    "For STEP_01: pre-links (result_document_ids) are usually empty, so actively "
    "associate documents to conditions using the document_inventory (document_type, "
    "extracted_fields, and the ocr_preview), not just the deterministic proposals. "
    "Run a relevance check against each document's OCR — read the first pages, and "
    "call get_document_ocr(full=True) only when the preview is inconclusive; prefer recall.\n"
    "On multi-party loans (a co-borrower is present), only match a document to a "
    "condition when their parties overlap (document party_tags ∩ condition "
    "target_parties); loan-level docs and generic conditions apply to all parties.\n"
    "For STEP_02 through STEP_06: first load the category's conditions and their "
    "candidate documents. If a condition is ambiguous or you need the standard a "
    "document must meet, call load_guideline_sections as a REFERENCE (the condition "
    "text is always primary; never invent requirements). Then reason as a senior "
    "underwriter over each document's structured extracted_fields and OCR text "
    "(use get_document_ocr to read the full OCR when needed) to decide fulfillment "
    "for each condition. "
    "Produce one evaluation per condition with result, confidence, satisfied_points, "
    "missing_or_unclear_points, recommended_next_action, and guideline_refs.\n"
    "If a category has no conditions, immediately call save_step_report and move on."
)


# ---------------------------------------------------------------------------
# Message summarization
# ---------------------------------------------------------------------------

_STEP_SAVE_REPORT_PATTERN = "Step report saved for "


def _extract_step_from_tool_message(msg: ToolMessage) -> str | None:
    content = msg.content if isinstance(msg.content, str) else ""
    if _STEP_SAVE_REPORT_PATTERN in content:
        after = content.split(_STEP_SAVE_REPORT_PATTERN, 1)[1]
        return after.split(".")[0].strip()
    return None


def _summarize_completed_steps(
    messages: list[BaseMessage],
    current_step: str | None,
    step_reports: dict,
) -> list[BaseMessage]:
    """
    Compress messages from completed steps into a single summary message.

    Keeps the first HumanMessage (initial instructions) and all messages from
    the current step in full detail. Everything in between is replaced by a
    compact summary built from step_reports.
    """
    if not messages or not current_step or not step_reports:
        return messages

    boundary_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, ToolMessage):
            step_id = _extract_step_from_tool_message(msg)
            if step_id and step_id != current_step:
                boundary_idx = i
                break

    if boundary_idx < 3:
        return messages

    # Extend boundary forward to include sibling ToolMessages of the same batch.
    boundary_tm = messages[boundary_idx]
    if isinstance(boundary_tm, ToolMessage) and hasattr(boundary_tm, "tool_call_id"):
        parent_ids: set[str] = set()
        for i in range(boundary_idx - 1, -1, -1):
            msg = messages[i]
            if isinstance(msg, AIMessage) and msg.tool_calls:
                ids = {tc.get("id", "") for tc in msg.tool_calls}
                if boundary_tm.tool_call_id in ids:
                    parent_ids = ids
                    break
            elif isinstance(msg, ToolMessage):
                continue
            else:
                break
        if parent_ids:
            for i in range(boundary_idx + 1, len(messages)):
                msg = messages[i]
                if isinstance(msg, ToolMessage) and hasattr(msg, "tool_call_id") and msg.tool_call_id in parent_ids:
                    boundary_idx = i
                elif not isinstance(msg, ToolMessage):
                    break

    summary_lines = ["[COMPLETED STEPS SUMMARY]", ""]
    for step_id, report in sorted(step_reports.items()):
        summary_text = report.get("summary", "No summary.")
        if len(summary_text) > 300:
            summary_text = summary_text[:300] + "..."
        summary_lines.append(f"## {step_id}: {summary_text}")
    summary_lines.append("")
    summary = "\n".join(summary_lines)

    first_human = None
    for msg in messages:
        if isinstance(msg, HumanMessage):
            first_human = msg
            break

    current_step_messages = messages[boundary_idx + 1:]

    needed_tool_call_ids: set[str] = set()
    for msg in current_step_messages:
        if isinstance(msg, ToolMessage) and hasattr(msg, "tool_call_id"):
            needed_tool_call_ids.add(msg.tool_call_id)
    for msg in current_step_messages:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                needed_tool_call_ids.discard(tc.get("id", ""))

    prefix_messages: list[BaseMessage] = []
    if needed_tool_call_ids:
        for i in range(boundary_idx, -1, -1):
            msg = messages[i]
            if isinstance(msg, AIMessage) and msg.tool_calls:
                ids_in_msg = {tc.get("id", "") for tc in msg.tool_calls}
                if ids_in_msg & needed_tool_call_ids:
                    prefix_messages.insert(0, msg)
                    kept_ids = {
                        m.tool_call_id for m in current_step_messages
                        if isinstance(m, ToolMessage) and hasattr(m, "tool_call_id")
                    }
                    for j in range(i + 1, boundary_idx + 1):
                        m2 = messages[j]
                        if (
                            isinstance(m2, ToolMessage)
                            and hasattr(m2, "tool_call_id")
                            and m2.tool_call_id in ids_in_msg
                            and m2.tool_call_id not in kept_ids
                        ):
                            prefix_messages.append(m2)
                    needed_tool_call_ids -= ids_in_msg
                    if not needed_tool_call_ids:
                        break

    result: list[BaseMessage] = []
    if first_human:
        result.append(first_human)
    result.append(SystemMessage(content=summary))
    result.extend(prefix_messages)
    result.extend(current_step_messages)

    return result


# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------


def orchestrator_node(state: EvaluatorState) -> dict:
    """Main ReAct node: scope tools, inject plan, summarize, invoke the LLM."""
    step_tools = resolve_tools_for_step(state)
    llm_with_tools = _llm.bind_tools(step_tools)

    messages: list[BaseMessage] = list(state.get("messages", []))
    current_step = state.get("current_step") or "STEP_00"
    step_reports = state.get("step_reports", {})

    has_human = any(isinstance(m, HumanMessage) for m in messages)
    if not has_human:
        messages = [HumanMessage(content=_DEFAULT_INITIAL_PROMPT)] + messages

    messages = _summarize_completed_steps(messages, current_step, step_reports)

    plan = resolve_plan_for_step(state)
    system_parts: list[str] = []
    if plan:
        system_parts.append(f"[CURRENT STEP PLAN]\n\n{plan}")

    non_system: list[BaseMessage] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            system_parts.append(msg.content if isinstance(msg.content, str) else str(msg.content))
        else:
            non_system.append(msg)

    if system_parts:
        injected = [SystemMessage(content="\n\n---\n\n".join(system_parts))] + non_system
    elif not non_system:
        injected = [SystemMessage(content=_SYSTEM_PROMPT)]
    else:
        injected = non_system

    response: AIMessage = llm_with_tools.invoke(injected)
    return {"messages": [response]}


def should_continue(state: EvaluatorState) -> Literal["tools", "end"]:
    messages = state.get("messages", [])
    if not messages:
        return "end"
    last = messages[-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return "end"


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

_tool_node = ToolNode(ALL_TOOLS)

_builder = StateGraph(EvaluatorState)
_builder.add_node("orchestrator", orchestrator_node)
_builder.add_node("tools", _tool_node)

_builder.set_entry_point("orchestrator")
_builder.add_conditional_edges(
    "orchestrator",
    should_continue,
    {"tools": "tools", "end": END},
)
_builder.add_edge("tools", "orchestrator")


def build_graph(*, checkpointer=None, name: str = "conditions-evaluator"):
    """Compile the evaluator graph.

    AWS injects a DynamoDB checkpointer; LangGraph Cloud / local leave it None.
    """
    compiled = _builder.compile(checkpointer=checkpointer, name=name)
    return compiled.with_config({"recursion_limit": 150})


def make_graph(config=None):  # noqa: ARG001 — LangGraph Platform factory signature
    """Public factory for langgraph.json / LangGraph Cloud (RunnableConfig only)."""
    return build_graph()


# Backward-compatible module export for langgraph.json and local imports.
agent = build_graph()
