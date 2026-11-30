import asyncio
from collections.abc import Mapping
from .state import CausalAgentState, RagSubgraphState, WebSearchState
from langchain_core.output_parsers import StrOutputParser
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field
from typing import Literal, Optional, Any, List, Tuple, Dict
import copy
import logging
import json
import re
import io
import pandas as pd
import numpy as np
import networkx as nx
from mcp import ClientSession
from langgraph.func import task
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from Agent.llm_structured_output import StructuredOutputError, ainvoke_structured
from Agent.data_processing.parameters import execution_parameters, parameter_identity
from Agent.Report.time_series import (
    TIME_SERIES_OVERVIEW_KEY,
    build_time_series_overview,
    with_time_series_report_block,
)
from .fault_tolerance import (
    RAG_DEGRADATION_SUMMARY,
    build_rag_degradation_result,
)
from .analysis_context import (
    build_context_index,
    latest_user_message_text as _latest_human_text,
    rebuild_context_index as _rebuild_context_index,
    build_report_analysis_context,
    report_primary_result,
    report_data_metadata,
    context_algorithm_summary,
    context_facts_text,
    context_graph,
    index_prompt_view,
    match_context_hint,
)
from observability.logging_runtime import log_event


LOGGER = logging.getLogger(__name__)


def _log_node_degradation(
    failure_kind: str,
    fallback: str,
    *,
    exc_info: Any = None,
) -> None:
    """记录节点内部已经决定采用的最终降级，不包含业务正文。"""
    log_event(
        LOGGER,
        "job.node.degraded",
        details={
            "failure_kind": failure_kind,
            "final_attempt": 1,
            "fallback": fallback,
        },
        exc_info=exc_info,
    )

## 基本配置
from config.settings import settings

## 导入人设
## 因果分析人设
from .back_prompt import causal_prompt
## 数据分析人设
from .back_prompt import data_prompt
## 知识库查询人设
from .back_prompt import causal_rag_prompt
## 报告人设
from .back_prompt import causal_report_prompt

from Agent.causal_agent.web_search_node import (
    format_web_search_summary_for_prompt,
    generate_research_question,
    get_web_search_query,
    web_search,
    _merge_by_engine_top3,
)

# 数据库
from Database.analysis_contexts import (
    create_context_for_new_file,
    find_user_file_by_name,
    switch_to_context,
)


def resume_value_to_message_content(value: Any) -> str:
    """把 interrupt 恢复值转成消息可接受的文本，保留原值供节点逻辑继续使用。"""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return str(value)


def llm_prompt_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """过滤掉 ToolNode 内部转录，避免把工具调用协议消息回放给后续 LLM。"""
    safe_messages = []
    for message in messages:
        if isinstance(message, ToolMessage) or getattr(message, "type", None) == "tool":
            continue
        if getattr(message, "tool_calls", None) or getattr(message, "invalid_tool_calls", None):
            continue
        if getattr(message, "additional_kwargs", {}).get("tool_calls"):
            continue
        safe_messages.append(message)
    return safe_messages

class AgentIntentDecision(BaseModel):
    """agent 节点的结构化意图判断。

    模型只表达意图、用户提到的上下文线索和澄清问题；分析上下文 ID、用户文件 ID
    和最终图路由都由后端根据 State 与数据库解析后写入。
    """

    intent: Literal[
        "normal_chat",
        "start_analysis",
        "answer_report",
        "revise_report",
        "rerun_analysis",
        "switch_analysis_context",
        "clarify",
    ] = Field(..., description="用户在当前这一轮的意图分类。")
    context_hint: Optional[str] = Field(
        None,
        description=(
            "仅当用户提到某个文件名、报告主题或历史分析时填写，内容必须是用户原话里的"
            "描述性文字；不要填写编号、ID 或数据库标识。"
        ),
    )
    clarification_question: Optional[str] = Field(
        None,
        description="仅当 intent 为 clarify 时填写要反问用户的问题。",
    )


# 意图到路由的映射由后端固定，模型不能直接决定图路由。
INTENT_ROUTES: Dict[str, str] = {
    "normal_chat": "normal_chat",
    "start_analysis": "data_processing",
    "answer_report": "inquiry_answer",
    "revise_report": "report",
    "rerun_analysis": "data_processing",
    "switch_analysis_context": "context_switch",
    "clarify": "inquiry_answer",
}

DEFAULT_CONTEXT_CLARIFICATION = (
    "我需要先确认您指的是哪一次分析。请说明文件名、目标变量或报告主题，我再继续。"
)

# 上下文解析失败的固定澄清文案：保证 inquiry_answer 一定能反问用户，
# 而不是把澄清请求交回模型自由发挥。
CLARIFICATION_DEFAULTS = {
    "clarify": DEFAULT_CONTEXT_CLARIFICATION,
    "inactive_context": "这个历史分析已经不再有效，请重新选择要进行的分析。",
    "no_match": (
        "我没有在本次会话里找到匹配的历史分析。请说明文件名、目标变量或报告主题，"
        "我再继续。"
    ),
    "file_not_in_library": (
        "我按文件名没有在您的文件库里找到这个文件。请先确认上传成功，"
        "再说一次文件名，或者直接在输入框里选择该文件重新发起分析。"
    ),
}

_CSV_NAME_PATTERN = re.compile(r"[\w\-.]+\.csv", flags=re.IGNORECASE)

# 意图判断只需要少量上下文：单条消息和整体都设上限，避免上一轮的长报告或长解释
# 整段重复进入提示词。
INTENT_HISTORY_MESSAGE_CHARS = 400
INTENT_HISTORY_TOTAL_CHARS = 2000


def _recent_history_text(state: CausalAgentState, limit: int = 20) -> str:
    """把最近的有界聊天历史渲染成单行文本，供意图判断使用。

    每条消息限制长度，整体也限制长度并优先保留最近的对话；超出部分只保留开头，
    保证意图判断的输入规模稳定。
    """
    rendered: list[str] = []
    for message in list(state.get("messages", []))[-max(1, int(limit)) :]:
        content = getattr(message, "content", "")
        if not isinstance(content, str) or not content.strip():
            continue
        text = content.strip()
        if len(text) > INTENT_HISTORY_MESSAGE_CHARS:
            text = text[:INTENT_HISTORY_MESSAGE_CHARS] + "…"
        role = "用户" if isinstance(message, HumanMessage) else "助手"
        rendered.append(f"{role}：{text}")
    kept: list[str] = []
    total = 0
    for line in reversed(rendered):
        if kept and total + len(line) > INTENT_HISTORY_TOTAL_CHARS:
            break
        kept.append(line)
        total += len(line)
    return "\n".join(reversed(kept))


def _frozen_filename(state: CausalAgentState) -> Optional[str]:
    """读取当前 Job 冻结文件的文件名。"""
    file_summary = state.get("file_summary") or {}
    filename = file_summary.get("filename")
    return filename if isinstance(filename, str) and filename.strip() else None


def _names_other_file(text: str, frozen_filename: Optional[str]) -> bool:
    """判断消息是否点名了当前 Job 冻结文件之外的其他 CSV 文件。"""
    for name in _CSV_NAME_PATTERN.findall(text):
        if frozen_filename and name.casefold() == frozen_filename.casefold():
            continue
        return True
    return False


def _is_explicit_causal_analysis_request(
    text: str,
    frozen_filename: Optional[str] = None,
) -> bool:
    """Detect requests that should deterministically enter the causal analysis flow."""
    normalized = text.lower()
    has_data_target = any(token in normalized for token in (".csv", "csv", "pc")) or any(
        token in text for token in ("文件", "数据", "读取", "上传")
    )
    has_causal_intent = any(
        token in text
        for token in ("因果分析", "因果推断", "因果边", "边合理性", "后处理", "因果发现")
    )
    has_action = any(
        token in text
        for token in ("分析", "执行", "运行", "读取", "处理", "生成报告", "立即", "使用")
    )
    if not (has_data_target and has_causal_intent and has_action):
        return False
    # 点名了另一个文件时必须交给意图模型与上下文切换处理，否则会拿当前 Job 冻结的
    # 文件去回答另一个文件的问题。
    return not _names_other_file(text, frozen_filename)


def _current_context(state: CausalAgentState) -> dict:
    """读取当前分析上下文的只读投影。"""
    context = state.get("analysis_context")
    return context if isinstance(context, dict) else {}


def _has_available_report(state: CausalAgentState) -> bool:
    """判断当前 Job 是否已有可回答的报告事实。"""
    if _report_document_from_state(state) is not None:
        return True
    context = _current_context(state)
    return bool(context.get("latest_report_message_id") or context.get("latest_report_title"))


def _coerce_agent_decision(value: Any) -> Optional[AgentIntentDecision]:
    """把 State 里的字典还原为结构化意图；非法内容按缺失处理。"""
    if isinstance(value, AgentIntentDecision):
        return value
    if not isinstance(value, dict):
        return None
    try:
        return AgentIntentDecision.model_validate(value)
    except Exception:
        return None


def _clarification_question(state: CausalAgentState) -> Optional[str]:
    """读取本轮需要反问用户的问题，优先使用上下文解析的结果。"""
    for source in (state.get("context_resolution"), state.get("agent_decision")):
        if not isinstance(source, dict):
            continue
        question = source.get("clarification_question")
        if isinstance(question, str) and question.strip():
            return question.strip()
    return None


def _resolve_agent_route(
    state: CausalAgentState,
    decision: Optional[AgentIntentDecision],
    *,
    has_report: bool,
) -> tuple[str, str, Optional[str]]:
    """把结构化意图映射为后端路由，返回路由、报告模式和澄清问题。"""
    if decision is None:
        return "normal_chat", "normal_generation", None
    intent = decision.intent
    if intent == "clarify":
        question = (decision.clarification_question or "").strip()
        return (
            "inquiry_answer",
            "normal_generation",
            question or DEFAULT_CONTEXT_CLARIFICATION,
        )
    if intent in {"answer_report", "revise_report"} and not has_report:
        # 没有可引用的报告时不能进入报告回答或报告修订。
        _log_node_degradation("missing_report_context", "normal_chat")
        return "normal_chat", "normal_generation", None
    if intent == "revise_report":
        return "report", "full_regeneration_from_context", None
    if intent == "switch_analysis_context":
        return "context_switch", "normal_generation", None
    if intent == "rerun_analysis":
        hint = (decision.context_hint or "").strip()
        route = "context_switch" if hint else "data_processing"
        return route, "normal_generation", None
    if intent == "start_analysis":
        return "data_processing", "normal_generation", None
    return INTENT_ROUTES.get(intent, "normal_chat"), "normal_generation", None


AGENT_INTENT_PROMPT = """
            你是一个专业的AI助手路由中枢，负责判断用户在当前这一轮想做什么。
            你只输出意图、上下文线索和必要的澄清问题；具体走哪个图节点、使用哪个
            分析上下文，都由后端根据你的意图和系统状态决定。

            # 用户这一轮的消息
            {messages}

            # 最近对话历史
            {recent_history}

            # 当前状态
            - 本轮是否已经拿到可用的分析结果：{has_tool_results}
            - 当前是否已有可回答的报告：{has_report}

            # 当前分析上下文
            {context_summary}

            # 同一会话里的历史分析
            {context_index}

            # 可选意图（只能选一个）
            1. start_analysis：用户要求对数据做新的因果分析。
            2. answer_report：用户针对已有报告或已有分析结果提问。
            3. revise_report：用户要求修改或重写已有报告。
            4. rerun_analysis：用户要求重新执行分析，或换参数重跑。
            5. switch_analysis_context：用户想回到另一个文件或另一次历史分析。
            6. normal_chat：与因果分析无关的普通对话。
            7. clarify：信息不足以判断用户指哪一次分析，需要反问用户。

            # 输出要求
            - 只按 AgentIntentDecision 的结构返回 JSON，不要包含 Markdown 或解释文字。
            - context_hint 只在用户提到文件名、报告主题或历史分析时填写，必须使用用户
              原话里的描述性文字。
            - 不要输出任何编号、ID、文件主键或数据库字段。
            - clarification_question 只在 intent 为 clarify 时填写，其他情况留空。
            """


async def agent_node(state: CausalAgentState, llm: ChatOpenAI) -> dict:
    """
    Agent 节点是图的起点：先用确定性规则处理明确的失败与明确的分析请求，
    再用一次结构化调用判断意图，最后由后端把意图映射为图路由。
    """
    causal_analysis_result = state.get('causal_analysis_result') or {}
    if causal_analysis_result and causal_analysis_result.get("success") is False:
        error_message = (
            causal_analysis_result.get("message")
            or causal_analysis_result.get("error")
            or "因果分析工具执行失败。"
        )
        response_message = AIMessage(
            content=f"决策：普通问答。工具执行失败：{error_message}",
            name="agent"
        )
        return {"messages": [response_message], "route_decision": "normal_chat"}

    # 检查生成报告所需的有效分析结果是否已存在。
    has_tool_results = causal_analysis_result.get("success") is True

    latest_human_text = _latest_human_text(state)
    if not has_tool_results and (
        state.get("clarification_restart")
        or _is_explicit_causal_analysis_request(latest_human_text, _frozen_filename(state))
    ):
        response_message = AIMessage(content="决策：进入数据处理流程。", name="agent")
        return {
            "messages": [response_message],
            "route_decision": "data_processing",
            "analysis_question": latest_human_text,
            "agent_decision": {"intent": "start_analysis"},
            "report_revision_mode": "normal_generation",
        }

    has_report = _has_available_report(state)
    context = _current_context(state)
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", AGENT_INTENT_PROMPT),
            ("human", "请根据上述指示判断意图。"),
        ]
    )
    decision: Optional[AgentIntentDecision] = None
    try:
        decision = await ainvoke_structured(
            llm=llm,
            schema=AgentIntentDecision,
            prompt=prompt,
            inputs={
                "messages": latest_human_text,
                "recent_history": _recent_history_text(state),
                "has_tool_results": has_tool_results,
                "has_report": has_report,
                "context_summary": context_facts_text(context) if context else "当前没有已保存的分析上下文。",
                "context_index": index_prompt_view(state.get("analysis_context_index"))
                or "没有其他历史分析。",
            },
            node_name="agent",
        )
    except StructuredOutputError:
        _log_node_degradation("structured_output_error", "normal_chat")

    route_decision, revision_mode, _clarification = _resolve_agent_route(
        state,
        decision,
        has_report=has_report,
    )

    # 根据后端映射出的路由生成用于审计的展示消息。
    if route_decision == "data_processing":
        response_message = AIMessage(content="决策：进入因果分析流程。", name="agent")
    elif route_decision == "report":
        response_message = AIMessage(content="决策：按当前分析上下文重新生成报告。", name="agent")
    elif route_decision == "inquiry_answer":
        response_message = AIMessage(content="决策：根据当前分析上下文回答。", name="agent")
    elif route_decision == "context_switch":
        response_message = AIMessage(content="决策：切换分析上下文。", name="agent")
    else:  # 'normal_chat'
        response_message = AIMessage(content="决策：普通问答。", name="agent")

    update: dict = {
        "messages": [response_message],
        "route_decision": route_decision,
        "report_revision_mode": revision_mode,
    }
    if route_decision in {"data_processing", "context_switch"}:
        update["analysis_question"] = latest_human_text
    if decision is not None:
        decision_dump = decision.model_dump()
        if _clarification:
            # 模型只给意图而没写澄清问题时，用后端默认问题补齐，
            # 保证 inquiry_answer 真的反问用户而不是当成普通追问。
            decision_dump["clarification_question"] = _clarification
        update["agent_decision"] = decision_dump
    return update


def _apply_frozen_input(runtime: Any, snapshot: Optional[dict]) -> None:
    """把服务端刚提交的冻结文件快照同步到本次 invocation 的输入引用。"""
    if not snapshot:
        return
    identity = getattr(getattr(runtime, "context", None), "trusted_identity", None)
    frozen_input = getattr(identity, "frozen_input", None)
    if frozen_input is None:
        return
    frozen_input.apply_snapshot(
        user_file_id=snapshot.get("input_user_file_id"),
        object_id=snapshot.get("input_object_id"),
        content_hash=snapshot.get("input_file_hash"),
        filename=snapshot.get("input_filename"),
    )


def _context_projection(context_row: dict) -> dict:
    """把上下文行投影成可写入 State 的只读视图。"""
    keys = (
        "analysis_context_id",
        "filename",
        "target",
        "treatment",
        "analysis_question",
        "latest_algorithm_summary",
        "latest_rag_evidence",
        "latest_web_evidence",
        "latest_report_message_id",
        "latest_report_id",
        "latest_report_title",
        "updated_at",
    )
    return {
        key: context_row[key]
        for key in keys
        if context_row.get(key) is not None
    }


def _context_has_confirmed_facts(context_row: dict) -> bool:
    """判断上下文是否已经有可以复用的分析结论或报告。"""
    return bool(
        context_row.get("latest_algorithm_summary")
        or context_row.get("latest_report_message_id")
        or context_row.get("latest_report_title")
    )


def _switch_followup_route(*, intent: Optional[str], context_row: dict) -> str:
    """按原意图和目标上下文的事实决定切换之后的下一步。"""
    if intent == "rerun_analysis":
        return "data_processing"
    if _context_has_confirmed_facts(context_row):
        return "inquiry_answer"
    return "data_processing"


def _context_candidates_text(candidates: list) -> str:
    """把歧义候选渲染成一条可读清单。"""
    lines = []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        parts = [str(entry.get("filename") or "未记录")]
        if entry.get("target"):
            parts.append(f"目标变量 {entry['target']}")
        if entry.get("treatment"):
            parts.append(f"处理变量 {entry['treatment']}")
        if entry.get("latest_report_title"):
            parts.append(f"报告 {entry['latest_report_title']}")
        lines.append("、".join(parts))
    return "\n".join(f"- {line}" for line in lines)


def _switched_context_state(
    *,
    context_row: dict,
    previous_context: Any,
    previous_index: Any,
    file_snapshot: Optional[dict],
    route: str,
    resolution: dict,
) -> dict:
    """构造切换成功后的状态更新，只保留目标上下文确认过的事实。"""
    projection = _context_projection(context_row)
    update: dict = {
        "analysis_context": projection,
        "analysis_context_index": _rebuild_context_index(
            previous_index,
            previous_context,
            projection.get("analysis_context_id"),
        ),
        "context_resolution": resolution,
        "route_decision": route,
        "report_revision_mode": "normal_generation",
        "messages": [
            AIMessage(content="决策：已切换分析上下文。", name="context_switch")
        ],
        "analysis_parameters": None,
        "analysis_parameter_changes": [],
        "causal_analysis_result": None,
        "knowledge_base_result": None,
        "web_search_result": None,
        "postprocess_result": None,
        "preprocess_summary": None,
        "preprocess_version_id": None,
        "chart_assets": None,
        "report_document": None,
        "deep_agent_algorithm_results": {},
        "deep_agent_action_ledger": {},
        "deep_agent_rag_evidence": {},
        "deep_agent_web_evidence": {},
        "deep_agent_decision": None,
        "deep_agent_structured_response": None,
        "deep_agent_accepted_decision": None,
        "deep_agent_retry_instruction": "",
        "finalization_retry_count": 0,
        "finalization_status": None,
        "finalization_error": None,
        "deep_agent_budget_exhausted": False,
        "analysis_limitations": [],
    }
    if file_snapshot:
        update["file_summary"] = {
            "user_file_id": file_snapshot.get("input_user_file_id"),
            "object_id": file_snapshot.get("input_object_id"),
            "file_hash": file_snapshot.get("input_file_hash"),
            "filename": file_snapshot.get("input_filename"),
        }
    return update


def _clarification_update(
    *,
    question: Optional[str],
    status: str,
    details: Optional[dict] = None,
) -> dict:
    """构造回到澄清回答的状态更新；不修改 active 分析上下文。"""
    resolution: dict = {
        "status": status,
        "clarification_question": (
            question
            or CLARIFICATION_DEFAULTS.get(status)
            or DEFAULT_CONTEXT_CLARIFICATION
        ),
    }
    if details:
        resolution.update(details)
    return {
        "messages": [
            AIMessage(content="决策：需要先向用户澄清分析上下文。", name="context_switch")
        ],
        "route_decision": "inquiry_answer",
        "context_resolution": resolution,
    }


def _extract_filename_hint(hint: Any) -> Optional[str]:
    """从用户描述里取出疑似文件名。"""
    text = hint if isinstance(hint, str) else ""
    match = _CSV_NAME_PATTERN.search(text)
    return match.group(0) if match else None


async def context_switch_node(
    state: CausalAgentState,
    *,
    runtime: Any,
    config: Any = None,
) -> dict:
    """解析用户提到的历史分析或文件，并切换 Session 默认分析上下文。

    唯一命中才切换；多个命中、文件缺失、没有命中都会回到澄清问题，并且在用户确认前
    不修改 active_analysis_context_id。切换由带 Job fencing 的服务函数在一个事务里
    完成，节点重复执行得到同一个结果。
    """
    run_context = getattr(runtime, "context", None)
    identity = getattr(run_context, "trusted_identity", None)
    decision = state.get("agent_decision")
    decision_dict = decision if isinstance(decision, dict) else {}
    hint = decision_dict.get("context_hint")
    intent = decision_dict.get("intent")
    if identity is None:
        _log_node_degradation("missing_trusted_identity", "clarify")
        return _clarification_update(question=None, status="clarify")

    user_id = int(identity.user_id)
    session_id = str(identity.session_id)
    previous_context = state.get("analysis_context")
    previous_index = state.get("analysis_context_index")
    candidates = match_context_hint(hint, previous_index)
    # 目标可能就是当前上下文：用户没有点名别处，或点名的就是当前上下文时，
    # 不新建上下文，但需要确认当前 Job 的冻结输入与这个上下文一致。
    hint_text = hint.strip() if isinstance(hint, str) else ""
    current_context = previous_context if isinstance(previous_context, dict) else {}
    current_entry = (
        build_context_index([current_context])[0]
        if current_context.get("analysis_context_id")
        else {}
    )
    targets_current = bool(current_entry) and (
        (not hint_text and intent == "rerun_analysis")
        or bool(hint_text and match_context_hint(hint_text, [current_entry]))
    )
    if not candidates and targets_current:
        candidates = [current_entry]
    if len(candidates) > 1:
        return _clarification_update(
            question=(
                "同一份文件下存在多个分析，我不确定您指哪一次：\n"
                f"{_context_candidates_text(candidates)}\n"
                "请说明目标变量或报告标题，我再继续。"
            ),
            status="ambiguous_context",
            details={"candidate_count": len(candidates)},
        )
    if len(candidates) == 1:
        target_context_id = str(candidates[0].get("analysis_context_id") or "")
        if not target_context_id:
            return _clarification_update(question=None, status="clarify")
        result = await asyncio.to_thread(
            switch_to_context,
            user_id=user_id,
            session_id=session_id,
            job_id=str(identity.job_id),
            worker_id=identity.worker_id,
            attempt_count=int(identity.attempt_count),
            lease_epoch=int(identity.lease_epoch),
            context_id=target_context_id,
        )
        status = result.get("status")
        if status == "switched":
            context_row = result["context"]
            _apply_frozen_input(runtime, result.get("file_snapshot"))
            route = _switch_followup_route(intent=intent, context_row=context_row)
            return _switched_context_state(
                context_row=context_row,
                previous_context=previous_context,
                previous_index=previous_index,
                file_snapshot=result.get("file_snapshot"),
                route=route,
                resolution={
                    "status": "switched",
                    "analysis_context_id": target_context_id,
                    "file_changed": bool(result.get("file_changed")),
                    "followup_route": route,
                },
            )
        if status == "file_missing":
            return _clarification_update(
                question=(
                    "这次历史分析对应的文件已经不在您的文件库里，我无法继续使用它。"
                    "请重新上传该文件后再发起分析。"
                ),
                status="file_missing",
            )
        return _clarification_update(question=None, status="inactive_context")

    filename = _extract_filename_hint(hint)
    if filename:
        files = await asyncio.to_thread(find_user_file_by_name, user_id, filename)
        if len(files) == 1:
            result = await asyncio.to_thread(
                create_context_for_new_file,
                user_id=user_id,
                session_id=session_id,
                job_id=str(identity.job_id),
                worker_id=identity.worker_id,
                attempt_count=int(identity.attempt_count),
                lease_epoch=int(identity.lease_epoch),
                user_file_id=int(files[0]["user_file_id"]),
            )
            if result.get("status") in {"created", "reused"}:
                _apply_frozen_input(runtime, result.get("file_snapshot"))
                return _switched_context_state(
                    context_row=(
                        result.get("context")
                        or {
                            "analysis_context_id": result["analysis_context_id"],
                            "filename": (result.get("file_snapshot") or {}).get(
                                "input_filename"
                            ),
                        }
                    ),
                    previous_context=previous_context,
                    previous_index=previous_index,
                    file_snapshot=result.get("file_snapshot"),
                    route="data_processing",
                    resolution={
                        "status": result.get("status"),
                        "analysis_context_id": result["analysis_context_id"],
                        "followup_route": "data_processing",
                    },
                )
        if len(files) > 1:
            return _clarification_update(
                question=(
                    f"您的文件库里有多个名为 {filename} 的文件，请说明要使用哪一个。"
                ),
                status="ambiguous_file",
                details={"candidate_count": len(files)},
            )
        if not files:
            return _clarification_update(
                question=None,
                status="file_not_in_library",
                details={"filename": filename},
            )
    return _clarification_update(question=None, status="no_match")

from Agent.Report.assets import (
    build_causal_graph_model,
    build_chart_assets,
    build_report_resources,
    coerce_chart_assets,
    describe_chart_asset,
)
from Agent.Report.document import (
    CausalGraphModel,
    ChartAsset,
    MarkdownBlock,
    ReportDraft,
    ReportDocument,
    build_report_document,
    iter_report_blocks,
    report_document_summary,
    resolve_report_graph_blocks,
)


async def preprocess_node(
    state: CausalAgentState,
    llm: ChatOpenAI,
    *,
    runtime: Any = None,
) -> dict:
    """
    项目预处理模块:
    1.  从状态(state)中加载 DataFrame 和数据摘要。
    2.  调用 `build_chart_assets` 生成结构化图表资源。
        - 图表资源生成失败时会跳过此步并记录日志，不阻断后续流程。
    3.  调用 LLM 对数据摘要进行自然语言总结。
    4.  将图表和总结存入状态，然后直接进入下一步。
    """
    from Agent.deep_agent_tools.preprocessing import build_data_profile
    from Agent.data_processing.persistence import (
        read_bound_dataset,
        read_bound_dataset_identity,
    )

    context = getattr(runtime, "context", None)
    identity = getattr(context, "trusted_identity", None)
    if identity is None:
        raise RuntimeError("重建分析数据需要可信 Job 身份。")
    await context.ensure_active()
    bound_identity = await asyncio.to_thread(read_bound_dataset_identity, identity)
    if bound_identity is None:
        raise RuntimeError("当前 Job 没有经过独立校验并绑定的数据集。")
    expected_dataset_id = state.get("prepared_dataset_id")
    if expected_dataset_id is not None and int(expected_dataset_id) != int(bound_identity["dataset_id"]):
        raise RuntimeError("checkpoint 中的数据集身份与 MySQL 绑定记录不一致。")
    if identity.analysis_input is None:
        raise RuntimeError("可信 Job 身份缺少分析数据引用。")
    identity.analysis_input.bind(
        dataset_id=int(bound_identity["dataset_id"]),
        object_id=int(bound_identity["data_object_id"]),
        content_hash=str(bound_identity["data_hash"]),
        filename=str(bound_identity["filename"]),
        semantic_kinds=bound_identity["semantic_kinds"],
        research_identity=parameter_identity(bound_identity["analysis_parameters"]),
        time_series=bound_identity.get("time_series"),
    )
    bound_data = await asyncio.to_thread(
        read_bound_dataset,
        identity,
        source_hash=identity.source_input_identity(),
    )
    await context.check_after_call()
    if int(bound_data["dataset_id"]) != int(bound_identity["dataset_id"]):
        raise RuntimeError("读取到的数据集与 Job 当前绑定身份不一致。")
    try:
        csv_text = bound_data["data_bytes"].decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeError("已绑定数据集不是有效的 UTF-8 CSV。") from exc
    df = await asyncio.to_thread(pd.read_csv, io.StringIO(csv_text), low_memory=False)
    profile = build_data_profile(df)

    from Agent.Processing.fold_processing import (
        get_data_summary,
    )
    from Agent.Processing.fold_verify import validate_analysis
    from Agent.Processing.nonlinearity import measure_nonlinearity

    source_parameters = dict(bound_identity["analysis_parameters"])
    prepared_metadata = bound_data["metadata"]
    resolved_parameters = execution_parameters(source_parameters, prepared_metadata)
    summary = get_data_summary(df)
    for column, kind in bound_identity["semantic_kinds"].items():
        if column not in summary["column_profiles"]:
            raise RuntimeError("已校验的测量声明引用了缺失的输出列。")
        summary["column_profiles"][column]["measurement_semantics"] = {
            "kind": kind, "status": "user_stated", "source": "validated_research_spec",
            "candidates": [],
        }
    validation_code, validation_issues, recommendations = validate_analysis(
        summary,
        target=resolved_parameters.get("target"),
        treatment=resolved_parameters.get("treatment"),
    )
    if validation_code == 2:
        raise RuntimeError("目标变量或处理变量未映射到经过校验的数据集。")
    summary.update(
        {
            **source_parameters,
            # 原始研究角色与解析后的执行列同时保留；报告只展示研究角色。
            "research_roles": {
                "target": source_parameters.get("target"),
                "treatment": source_parameters.get("treatment"),
            },
            "role_columns": prepared_metadata.get("role_columns", {}),
            "measurement_columns": prepared_metadata.get("measurement_columns", {}),
            "transformations": prepared_metadata.get("transformations", []),
            "variable_semantics": prepared_metadata.get("variable_semantics", {}),
            "processing_summary": prepared_metadata.get("summary", ""),
            "processing_limitations": prepared_metadata.get("limitations", []),
            "analysis_dataset_id": int(bound_data["dataset_id"]),
            "analysis_dataset_hash": str(bound_data["data_hash"]),
            "source_file_hash": identity.source_input_identity(),
            "validation_issues": validation_issues,
            "recommendations": recommendations,
            "dataset_validation_report": bound_data["validation_report"],
            "data_profile": profile.model_dump(mode="json"),
            "data_preparation": {
                "source_filename": (state.get("file_summary") or {}).get("filename"),
                "analysis_filename": str(
                    prepared_metadata.get("output_filename") or "prepared.csv"
                ),
                "row_count": int(profile.row_count),
                "column_count": int(profile.column_count),
                "observation_unit": prepared_metadata.get("observation_unit"),
                "role_columns": prepared_metadata.get("role_columns", {}),
                "processing_summary": prepared_metadata.get("summary", ""),
                "transformations": list(prepared_metadata.get("transformations") or []),
                "limitations": list(prepared_metadata.get("limitations") or []),
            },
        }
    )
    summary["nonlinearity"] = measure_nonlinearity(df, summary)
    from Database.analysis_contexts import preprocess_version

    version_options = {
        "job_id": str(identity.job_id),
        "worker_id": identity.worker_id,
        "attempt_count": identity.attempt_count,
        "lease_epoch": identity.lease_epoch,
        "call_id": str(runtime.execution_info.task_id),
        "source_file_hash": identity.source_input_identity(),
        "recipe": {
            "pipeline": "bound_csv_profile_charts_summary_v1",
            "dataset_id": int(bound_data["dataset_id"]),
            "dataset_hash": str(bound_data["data_hash"]),
            "research_identity": parameter_identity(source_parameters),
        },
    }
    existing = await asyncio.to_thread(preprocess_version, **version_options)
    if existing is not None:
        version_id, output = existing
    else:
        chart_output = {}
        # 生成结构化图表资源
        try:
            chart_assets = await asyncio.to_thread(build_chart_assets, df, summary)
            chart_output = {
                asset_key: asset.model_dump(mode="json")
                for asset_key, asset in chart_assets.items()
            }
        except Exception:
            _log_node_degradation(
                "chart_asset_error",
                "skip_chart_assets",
                exc_info=True,
            )
            # 图表资源生成失败不阻断流程，记录日志后继续执行后续步骤

        # 3. 调用LLM进行自然语言总结
        prompt = ChatPromptTemplate.from_messages(
            [
                ("system",
                 """
                 system role: {system_role}
                 mission:
                你的任务是根据提供的数据摘要信息，为即将进行的因果分析撰写一段简洁明了的自然语言总结。

                # 数据摘要信息:
                {data_summary}

                # 你的任务:
                1.  **开篇总结**: 简要说明数据集的规模（行数和列数）。
                2.  **目标变量和处理变量的摘录**: 仅在已提供时摘录“target”和“treatment”；未指定时说明本次进行结构发现，不补造变量或阻断分析。
                3.  **风险提示**: 提及数据中存在的潜在问题，例如高缺失值列、常数列、高基数分类变量或疑似ID列。
                4.  **结论**: 给出一个总体评价，说明数据是否已准备好进行下一步的因果分析。
                5.  **线性/非线性说明**: 根据 `nonlinearity` 字段说明是否检出非线性及统计强度，不能据此断言真实机制；`verdict` 为 `linear` 只表示未检出显著非线性结构，不等于确定线性；`verdict` 为 `insufficient` 时说明本次未能评估。

                请使用清晰、专业的语言，让非技术人员也能理解数据的基本状况。
                """),
                ("human", "请根据上述指示和提供的数据摘要，生成总结报告。")
            ]
        )


        runnable = prompt | llm | StrOutputParser()

        preprocess_summary = await runnable.ainvoke({
            "data_summary": json.dumps(summary, indent=2, ensure_ascii=False),
            "system_role": data_prompt()
        })
        await context.check_after_call()
        version_id, output = await asyncio.to_thread(
            preprocess_version,
            output={"preprocess_summary": preprocess_summary, "chart_assets": chart_output},
            **version_options,
        )

    summary_message = AIMessage(
        content= "决策：数据预处理完成，进入工具处理路由",
        name="preprocess"
    )

    # 只返回新消息和需要更新的状态
    update = {
        "messages": [summary_message],
        **output,
        "preprocess_version_id": version_id,
        "analysis_parameters": summary,
        "analysis_parameter_changes": bound_identity["analysis_parameter_changes"],
        "data_profile": profile,
        "prepared_dataset_id": int(bound_data["dataset_id"]),
        "prepared_dataset_hash": str(bound_data["data_hash"]),
        "prepared_dataset_metadata": prepared_metadata,
        "analysis_file_summary": {
            "dataset_id": int(bound_data["dataset_id"]),
            "object_id": int(bound_data["data_object_id"]),
            "content_hash": str(bound_data["data_hash"]),
            "filename": str(prepared_metadata.get("output_filename") or "prepared.csv"),
            "rows": int(profile.row_count),
            "columns": list(profile.column_names),
        },
    }
    return update


from Agent.knowledge_base.query_rag import format_rag_summary_for_prompt
from Agent.tool_node.rag_query_task import rag_query_task
from Agent.tool_node.rag_questions import get_rag_questions
from Agent.tool_node.mcp_tool_call_adapter import normalize_mcp_tool_call_message
from Agent.tool_node.tool_message_adapter import (
    attach_tool_call_metadata,
    latest_ai_tool_call_ids,
    latest_matching_tool_result,
    parse_tool_message_json,
)


def _mcp_tool_name(tool: Any) -> str | None:
    """从 MCP/LangChain tool 对象或 OpenAI-style dict 中读取工具名。"""
    if isinstance(tool, dict):
        function = tool.get("function", {})
        return function.get("name") if isinstance(function, dict) else None
    return getattr(tool, "name", None)


def _has_mcp_tool(mcp_tools: list, tool_name: str) -> bool:
    """判断当前 MCP tool 列表是否包含指定工具。"""
    return any(_mcp_tool_name(tool) == tool_name for tool in mcp_tools)


def _explicit_direct_lingam_requested(state: CausalAgentState) -> bool:
    """检测用户是否明确要求使用 DirectLiNGAM。"""
    latest_text = _latest_human_text(state)
    normalized = latest_text.lower()
    compact = "".join(char for char in normalized if char.isalnum())
    return any(
        token in normalized
        for token in ("directlingam", "direct lingam", "direct-lingam", "direct_lingam")
    ) or "directlingam" in compact


def _direct_mcp_tool_call(
    tool_name: str,
    state: CausalAgentState,
    mcp_tools: list,
) -> AIMessage:
    """为确定性工具选择构造 ToolNode 可消费的标准 AIMessage。"""
    ai_message = AIMessage(
        content="",
        tool_calls=[
            {
                "name": tool_name,
                "args": {},
                "id": f"planner-{tool_name}-1",
                "type": "tool_call",
            }
        ],
    )
    return normalize_mcp_tool_call_message(ai_message, state, mcp_tools)


async def mcp_planner_node(state: CausalAgentState, llm: ChatOpenAI, mcp_tools: list) -> dict:
    """强制模型从可用 MCP tools 中选择一个，并返回标准 Tool Call。"""
    if not mcp_tools:
        raise RuntimeError("No MCP tools are available for causal analysis.")
    if (
        _explicit_direct_lingam_requested(state)
        and _has_mcp_tool(mcp_tools, "causal_direct_lingam")
    ):
        return {
            "messages": [
                _direct_mcp_tool_call("causal_direct_lingam", state, mcp_tools)
            ]
        }

    # 固定 tool_choice 的请求使用关闭 Thinking 的隔离副本。
    planner_llm = llm.model_copy(
        update={
            "extra_body": {
                **(llm.extra_body or {}),
                "thinking": {"type": "disabled"},
            }
        }
    )
    mcp_llm = planner_llm.bind_tools(
        mcp_tools,
        tool_choice="required",
        parallel_tool_calls=False,
    )
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            """你是 MCP 因果分析工具规划器。

            你的任务是你必须通过 tool call 选择一个最合适的因果分析工具；并且通过 tool calling 协议返回tool_calls
            返回不要普通回答，不要输出 JSON 文本。
            根据用户需求、数据摘要和预处理总结选择工具.""",
        ),
        (
            "human",
            "用户上下文：{messages}\n\n数据摘要：{data_summary}\n\n预处理总结：{preprocess_summary},请完成任务。",
        ),
    ])

    prompt_value = await prompt.ainvoke({
        "messages": llm_prompt_messages(state.get("messages", [])),
        "data_summary": json.dumps(state.get("analysis_parameters", {}), indent=2, ensure_ascii=False),
        "preprocess_summary": state.get("preprocess_summary", ""),
    })
    ai_message = await mcp_llm.ainvoke(prompt_value.to_messages())
    ai_message = normalize_mcp_tool_call_message(ai_message, state, mcp_tools)
    return {"messages": [ai_message]}


async def mcp_result_parser_node(state: CausalAgentState) -> dict:
    """解析 MCP ToolNode 产生的 ToolMessage，并把结果注入状态。"""
    messages = state.get("messages", [])
    latest_tool_message, latest_tool_call = latest_matching_tool_result(messages)
    if latest_tool_message is None:
        existing_result = state.get("causal_analysis_result")
        if isinstance(existing_result, dict) and existing_result.get("success") is False:
            return {
                "causal_analysis_result": existing_result,
                "tool_call_request": False,
            }
        return {
            "causal_analysis_result": {
                "success": False,
                "error": "MCP 工具没有返回与本次调用匹配的 ToolMessage。",
                "error_type": "MCPProtocolError",
            },
            "tool_call_request": False,
        }

    parsed = parse_tool_message_json(latest_tool_message)
    if parsed.get("error_type") == "ToolMessageProtocolError":
        parsed = {
            "success": False,
            "error": parsed.get("error", "MCP ToolMessage 不是合法 JSON。"),
            "error_type": "MCPProtocolError",
        }
    if type(parsed.get("success")) is not bool:
        _log_node_degradation("protocol_error", "mcp_failure_result")
        parsed = {
            "success": False,
            "error": "MCP 返回结果不符合协议：缺少布尔型 success 字段。",
            "error_type": "MCPProtocolError",
        }
    elif parsed.get("success") is True and set(parsed) == {"success", "data"}:
        _log_node_degradation("protocol_error", "mcp_failure_result")
        parsed = {
            "success": False,
            "error": "MCP 返回结果不符合协议：未返回结构化因果分析结果。",
            "error_type": "MCPProtocolError",
        }

    result = attach_tool_call_metadata(
        parsed,
        latest_tool_message,
        latest_tool_call,
    )
    return {
        "causal_analysis_result": result,
        "tool_call_request": bool(parsed.get("success")),
    }


async def rag_question_planner_node(
    state: RagSubgraphState,
    llm: ChatOpenAI,
    rag_tools: list,
    rag_available: bool = True,
) -> dict:
    """生成 RAG 问题，并通过私有 route 字段决定是否调用工具。"""
    if not rag_available or not rag_tools:
        return {
            "rag_route": "finish",
            "rag_status": "unavailable",
            "rag_questions": [],
            "rag_parse_result": build_rag_degradation_result(
                "RAG 知识库未初始化或工具未注册。"
            ),
        }

    max_questions = 3
    try:
        rag_questions = await get_rag_questions(state, llm, max_questions=max_questions)
    except StructuredOutputError as exc:
        return {
            "rag_route": "finish",
            "rag_status": "unavailable",
            "rag_questions": [],
            "rag_parse_result": build_rag_degradation_result(str(exc)),
        }
    tool_name = "rag_enrichment_search"
    tool_name = getattr(rag_tools[0], "name", tool_name)

    ai_message = AIMessage(
        content="",
        tool_calls=[
            {
                "name": tool_name,
                "args": {
                    "questions": rag_questions,
                    "max_results": 5,
                },
                "id": "rag_enrichment_search_1",
            }
        ],
    )
    return {
        "messages": [ai_message],
        "rag_questions": rag_questions,
        "rag_route": "call_tool",
        "rag_status": "available",
    }


async def rag_result_parser_node(state: RagSubgraphState) -> dict:
    """解析 RAG ToolMessage，只写入子图私有的中间结果。"""
    messages = state.get("messages", [])
    latest_tool_message, latest_tool_call = latest_matching_tool_result(messages)
    if latest_tool_message is None:
        error_message = (
            "No RAG tool result was produced."
            if latest_ai_tool_call_ids(messages)
            else "RAG ToolMessage 与本次调用不匹配。"
        )
        return {
            "rag_route": "finish",
            "rag_status": "protocol_error",
            "rag_tool_message": None,
            "rag_parse_result": build_rag_degradation_result(
                error_message,
                status="protocol_error",
            ),
        }

    parsed = parse_tool_message_json(latest_tool_message)
    if parsed.get("error_type") == "ToolMessageProtocolError":
        parsed = build_rag_degradation_result(
            parsed.get("error", "RAG ToolMessage 不是合法 JSON。"),
            status="protocol_error",
        )
        parsed["error_type"] = "ToolMessageProtocolError"
        rag_status = "protocol_error"
    elif type(parsed.get("success")) is not bool:
        parsed = build_rag_degradation_result(
            "RAG 工具返回结果缺少布尔型 success 字段。",
            status="protocol_error",
        )
        rag_status = "protocol_error"
    elif not parsed.get("success"):
        error_type = parsed.get("error_type")
        parsed = build_rag_degradation_result(
            parsed.get("error", "RAG 工具返回失败结果。"),
            status="unavailable",
        )
        if error_type:
            parsed["error_type"] = error_type
        rag_status = "unavailable"
    else:
        parsed["status"] = "available"
        rag_status = "available"
    result = attach_tool_call_metadata(
        parsed,
        latest_tool_message,
        latest_tool_call,
    )
    return {
        "rag_route": "finish",
        "rag_status": rag_status,
        "rag_tool_message": latest_tool_message,
        "rag_parse_result": result,
    }


async def rag_finalize_node(state: RagSubgraphState) -> dict:
    """统一生成子图最终输出，确保任何降级都具有稳定结构。"""
    status = state.get("rag_status")
    if status not in {"available", "unavailable", "protocol_error"}:
        status = "unavailable"

    parsed_result = state.get("rag_parse_result")
    if isinstance(parsed_result, dict):
        rag_output = dict(parsed_result)
        if rag_output.get("success") is False:
            if rag_output.get("status") not in {"unavailable", "protocol_error"}:
                rag_output["status"] = status
            rag_output.setdefault("summary", RAG_DEGRADATION_SUMMARY)
            rag_output.setdefault("questions", [])
            rag_output.setdefault("evidence_count", 0)
            rag_output.setdefault("error", "RAG 子图未生成有效结果。")
        else:
            rag_output.setdefault("status", "available")
            status = "available"
    else:
        rag_output = build_rag_degradation_result(
            "RAG 子图未生成有效解析结果。",
            status=status,
        )

    return {
        "rag_route": "finish",
        "rag_status": status,
        "rag_output": rag_output,
    }


async def rag_subgraph_adapter_node(
    state: CausalAgentState,
    *,
    rag_subgraph: Any,
    runtime: Runtime,
    config: RunnableConfig,
) -> dict:
    """把父 State 映射为 RAG 子图输入，并只投影最终结果回父图。"""
    rag_input: RagSubgraphState = {
        "messages": list(state.get("messages", [])),
        "analysis_parameters": state.get("analysis_parameters"),
        "preprocess_summary": state.get("preprocess_summary"),
        "causal_analysis_result": state.get("causal_analysis_result"),
    }
    subgraph_result = await rag_subgraph.ainvoke(
        rag_input,
        config=config,
        context=getattr(runtime, "context", None),
    )
    rag_output = (
        subgraph_result.get("rag_output")
        if isinstance(subgraph_result, dict)
        else None
    )
    if not isinstance(rag_output, dict):
        raise RuntimeError("RAG 子图未返回有效 rag_output。")
    status = rag_output.get("status")
    if status != "available":
        questions = rag_output.get("questions")
        question_count = len(questions) if isinstance(questions, list) else 0
        evidence_count = rag_output.get("evidence_count")
        if not isinstance(evidence_count, int) or isinstance(evidence_count, bool):
            evidence_count = 0
        log_event(
            LOGGER,
            "rag.enrichment.degraded",
            details={
                "status": status if status in {"unavailable", "protocol_error"} else "unavailable",
                "reason_code": "protocol_error" if status == "protocol_error" else "unavailable",
                "question_count": question_count,
                "evidence_count": max(0, evidence_count),
            },
        )
    return {"knowledge_base_result": rag_output}


async def web_search_planner_node(state: WebSearchState, llm: ChatOpenAI) -> dict:
    """两步生成联网搜索 query：先提炼具体问题，再针对问题生成 query。"""
    try:
        question = await generate_research_question(state, llm)
        r = await get_web_search_query(state, llm, question["question"])
        return {
            "planner": {
                "success": True,
                "research_question": question["question"],
                "query": r["query"],
                "query_en": r.get("query_en", ""),
                "reason": r.get("reason", ""),
                "error": None,
            }
        }
    except StructuredOutputError:
        _log_node_degradation(
            "structured_output_error",
            "web_search_planner_fallback",
        )
        return {
            "planner": {
                "success": False,
                "research_question": "",
                "query": "",
                "query_en": "",
                "reason": "",
                "error": "无法生成搜索 query",
            }
        }


async def academic_search_node(state: WebSearchState) -> dict:
    """单节点：一次 SearXNG 查询统一走 arxiv/crossref/openalex，按引擎分组各取 top-3。"""
    if not state.get("planner", {}).get("success"):
        return {
            "search": {
                "success": False,
                "results": [],
                "number_of_results": 0,
                "error": None,
            }
        }
    search_query = state["planner"].get("query_en") or state["planner"].get("query", "")
    payload = await asyncio.to_thread(web_search, search_query)
    results = _merge_by_engine_top3(payload["results"])
    return {
        "search": {
            "success": True,
            "results": results,
            "number_of_results": len(results),
            "error": None,
        }
    }


async def web_search_result_parser_node(state: WebSearchState) -> dict:
    """纯 snippet 出口：把 search 结果投影为 web_search_result，无 LLM 总结。"""
    p = state.get("planner", {})
    search = state.get("search", {})
    results = search.get("results", [])
    content = [
        {
            "url": r.get("url", ""),
            "title": r.get("title", ""),
            "text": r.get("snippet", ""),
            "source": "snippet",
            "origin": r.get("source", ""),
        }
        for r in results
    ]
    return {
        "web_search_result": {
            "success": bool(search.get("success")),
            "query": p.get("query", ""),
            "results": results,
            "content": content,
        }
    }


# 环路检测模块
from Agent.Postprocessing.cycles_check.detect_cycles import detect_cycles
from Agent.Postprocessing.cycles_check.extract_causal_return import extract_adjacency_matrix
from Agent.Postprocessing.cycles_check.fix_cycles import fix_cycles_with_llm

# 边评估模块
from Agent.Postprocessing.evaluate_edge.evaluate_edge_llm import evaluate_edges_with_llm
from Agent.Postprocessing.evaluate_edge.edge_utils import extract_critical_edges


def _matrix_convention_for_analysis(analysis_result: Dict[str, Any]) -> str:
    """根据显式字段、算法标识或 OLC 元数据确定邻接矩阵方向。"""
    explicit_convention = str(
        analysis_result.get("matrix_convention", "")
    ).strip().lower()
    if explicit_convention in {"target_to_source", "causallearn", "olc"}:
        return explicit_convention

    algorithm = str(analysis_result.get("algorithm", "")).strip().lower()
    raw_results = analysis_result.get("raw_results", {})
    if algorithm == "direct_lingam":
        return "target_to_source"
    if algorithm == "olc" or "coefficient_matrix" in raw_results:
        return "olc"
    return "causallearn"


def _as_revised_graph(
    graph_nodes: List[Dict[str, Any]],
    revised_edges: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """把内部 EdgeRecord 集合序列化成前端可直接渲染的 vis-network 图。"""
    vis_edges = []
    for edge in revised_edges:
        edge_type = edge.get("edge_type", "directed")
        if edge_type == "bidirected":
            arrows = "to,from"
        elif edge_type in {"directed", "partially_oriented"}:
            arrows = "to"
        else:
            arrows = ""

        vis_edge = {
            "from": edge["source"],
            "to": edge["target"],
            "arrows": arrows,
            "dashes": edge_type in {"undirected", "partially_oriented"},
            "label": edge.get("label", ""),
        }
        if "weight" in edge:
            vis_edge["weight"] = edge["weight"]
        vis_edges.append(vis_edge)

    return {"nodes": list(graph_nodes), "edges": vis_edges}


def _without_removed_edges(
    candidate_edges: List[Dict[str, Any]],
    removed_edges: List[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    """从 LLM 边评估候选中排除已经由环路修复真实删除的边。"""
    removed_keys = set(removed_edges)
    return [
        edge
        for edge in candidate_edges
        if (edge.get("source"), edge.get("target")) not in removed_keys
    ]


async def postprocess_node(state: CausalAgentState, llm: ChatOpenAI) -> dict:
    """
    后处理模块：
    1. 提取并验证因果图结构
    2. 环路检测和修正
    3. LLM辅助评估关键边的合理性
    4. 准备修正记录和格式化数据供报告使用
    
    技术说明：
        - 使用networkx进行图结构分析
        - 使用LLM进行环路修正和边评估决策
        - 所有修正操作都会被详细记录
    """
    degradation_logged = False

    def record_degradation(
        reason_code: str,
        affected_count: Any,
        *,
        exc_info: Any = None,
    ) -> None:
        """同一次后处理最多记录一个最终降级事件。"""
        nonlocal degradation_logged
        if degradation_logged:
            return
        try:
            safe_count = max(0, int(affected_count))
        except (TypeError, ValueError):
            safe_count = 0
        log_event(
            LOGGER,
            "job.postprocess.degraded",
            details={
                "reason_code": reason_code,
                "affected_count": safe_count,
            },
            exc_info=exc_info,
        )
        degradation_logged = True

    try:
        # 提取原始因果图
        analysis_result = state["causal_analysis_result"]
        adjacency_matrix, node_names = extract_adjacency_matrix(analysis_result)
        
        # 如果提取失败，返回错误
        if adjacency_matrix.size == 0:
            error_msg = "无法从分析结果中提取有效的因果图数据。"
            record_degradation("invalid_result", 0)
            # 只返回新消息和错误状态
            return {
                "messages": [AIMessage(content=f"决策：{error_msg}", name="postprocess")],
                "postprocess_result": {"error": error_msg}
            }
        
        # 创建原始图的副本用于修正
        working_matrix = adjacency_matrix.copy()
        matrix_convention = _matrix_convention_for_analysis(analysis_result)
        cycle_removed_edges: List[Tuple[str, str]] = []
        
        # 环路检测和修正
        has_cycle, cycles = detect_cycles(
            working_matrix,
            node_names,
            matrix_convention=matrix_convention,
        )
        if has_cycle:
            working_matrix, cycle_removed_edges = await asyncio.to_thread(
                fix_cycles_with_llm,
                working_matrix, 
                cycles, 
                node_names,
                llm, 
                state,
                matrix_convention=matrix_convention,
            )
            # 再次检测以确认环路已被消除
            has_cycle_after, _ = detect_cycles(
                working_matrix,
                node_names,
                matrix_convention=matrix_convention,
            )
            if has_cycle_after:
                record_degradation("postprocess_failed", len(cycles))
        
        # LLM评估关键边
        critical_edges, edge_debug_info = extract_critical_edges(analysis_result)
        candidate_edge_count = edge_debug_info.get("candidate_edge_count", 0)
        normalized_edge_count = edge_debug_info.get("normalized_edge_count", 0)
        if candidate_edge_count != normalized_edge_count:
            error_msg = (
                "因果边结构校验失败："
                f"候选边 {candidate_edge_count} 条，仅成功规范化 {normalized_edge_count} 条。"
            )
            try:
                affected_count = int(candidate_edge_count) - int(normalized_edge_count)
            except (TypeError, ValueError):
                affected_count = 0
            record_degradation("invalid_result", affected_count)
            return {
                "messages": [
                    AIMessage(
                        content=f"后处理遇到问题: {error_msg}\n\n将使用原始分析结果继续生成报告。",
                        name="postprocess",
                    )
                ],
                "postprocess_result": {
                    "error": error_msg,
                    "original_graph": analysis_result.get("data", {}),
                    "edge_evaluation_debug": edge_debug_info,
                },
            }
        critical_edges = _without_removed_edges(critical_edges, cycle_removed_edges)
        
        edge_evaluations: Dict[str, Any] = {}
        if critical_edges:
            edge_evaluations = await asyncio.to_thread(evaluate_edges_with_llm, critical_edges, state, llm)
        else:
            edge_evaluations = {
                "schema_version": "edge_evaluation_v2",
                "decisions": [],
                "revised_edges": [],
                "revision_summary": "",
                "confidence": "low",
            }

        serialized_cycle_removals = [
            {"source": source, "target": target}
            for source, target in cycle_removed_edges
        ]
        edge_evaluations = {
            **edge_evaluations,
            "cycle_removed_edges": serialized_cycle_removals,
        }
        
        
        revised_edges = edge_evaluations.get(
            "revised_edges",
            edge_evaluations.get("decision", []),
        )
        revision_summary = edge_evaluations.get(
            "revision_summary",
            edge_evaluations.get("reason", ""),
        )
        if cycle_removed_edges:
            cycle_summary = "环路修订删除边：" + "、".join(
                f"{source} -> {target}" for source, target in cycle_removed_edges
            )
            revision_summary = "；".join(
                summary for summary in (cycle_summary, revision_summary) if summary
            )

        # 准备结构化输出
        postprocess_result = {
            "original_graph": state["causal_analysis_result"].get("data", {}),
            "revised_graph": _as_revised_graph(
                analysis_result.get("data", {}).get("nodes", []),
                revised_edges,
            ),
            "revision_summary": revision_summary,
            "edge_evaluation": edge_evaluations,
            "edge_evaluation_debug": {
                **edge_debug_info,
                "ran": bool(critical_edges),
                "schema_version": edge_evaluations.get("schema_version", ""),
                "decision_count": len(edge_evaluations.get("decisions", [])),
                "revised_edge_count": len(revised_edges),
                "cycle_removed_count": len(cycle_removed_edges),
                "confidence": edge_evaluations.get("confidence", ""),
            },
            "had_cycles": has_cycle,
            "num_cycles_fixed": len(cycle_removed_edges),
            "matrix_convention": matrix_convention,
        }
        
        state["postprocess_result"] = postprocess_result
        
        
        # 收集需要返回的新消息
        new_messages = []
        
        # 如果有环路被修正，添加额外说明
        if has_cycle:
            explanation = f"\n\n**注意**：原始图中检测到 {len(cycles)} 个环路，部分已通过LLM辅助决策进行修正。理由如下：{revision_summary}"
            new_messages.append(AIMessage(content=explanation, name="postprocess"))
        
        new_messages.append(AIMessage(
            content="决策：后处理完成，准备进入报告生成阶段",
            name="postprocess"
        ))

        # 只返回新消息和后处理结果
        return {
            "messages": new_messages,
            "postprocess_result": state["postprocess_result"]
        }
        
    except Exception as e:
        record_degradation("postprocess_failed", 0, exc_info=True)
        postprocess_result = {"error": str(e) + f"\n\n将使用原始分析结果继续生成报告。"}
        # 异常处理：记录错误但不中断流程
        error_message = AIMessage(
            content=f"后处理遇到问题: {str(e)}\n\n将使用原始分析结果继续生成报告。",
            name="postprocess"
        )
        
        # 只返回新消息和错误状态
        return {
            "messages": [error_message],
            "postprocess_result": postprocess_result
        }

## 调用元数据
def _causal_method_context_for_report(analysis_result: Dict[str, Any]) -> str:
    """读取执行时的方法快照，不根据工具名推断算法或套用其他方法的假设。"""
    return _prompt_json([{key: result.get(key) for key in ("algorithm", "method", "implementation", "data_view")}
                         for result in analysis_result.get("results", [])])


def _report_language_instruction() -> str:
    """返回报告语言优先级，交由模型按用户请求决定具体语言。"""

    return (
        "报告输出语言规则（按优先级）：用户明确指定报告语言时，严格使用该语言；"
        "未指定时，使用用户当前请求的主要语言；无法判断时默认使用中文。"
        "不要因为系统提示、知识库、工具结果或变量名的语言改变报告语言。"
    )


REPORT_GRAPH_ASSET_KEY = "graph_main"


def _report_revision_instruction(regeneration: bool) -> str:
    """按报告模式给出受控说明：修订只能复用当前上下文已确认的事实。"""
    if not regeneration:
        return "本次是首次生成报告，请根据当前分析结果完整撰写。"
    return (
        "本次是按当前分析上下文重新生成完整报告。只能使用上面列出的当前分析上下文事实"
        "（文件、分析参数、算法结果、因果边和检索证据）；不得修改算法图，不得新增上下文"
        "中没有的因果结论、数值或数据；上下文没有图表资源时不要生成 chart 块。"
    )


def _static_report_graph(
    result: Mapping[str, Any] | None, *, key: str, graph_source: str,
) -> CausalGraphModel | None:
    if result is None or not result.get("graph"):
        return None
    graph = dict(
        result["graph"], graph_semantics=result.get("graph_semantics"),
        diagnostics=result.get("diagnostics"),
    )
    return build_causal_graph_model(
        graph, graph_id=key, algorithm=str(result.get("algorithm") or ""), graph_source=graph_source,
    )


def _report_graph_asset(
    state: CausalAgentState, *, facts: Mapping[str, Any] | None = None,
) -> CausalGraphModel | None:
    """从门禁接受的主结果构建静态主图。"""
    if facts is None:
        facts = build_report_analysis_context(state)
    source = "analysis_context" if state.get("report_revision_mode") == "full_regeneration_from_context" else "original"
    return _static_report_graph(report_primary_result(facts), key=REPORT_GRAPH_ASSET_KEY, graph_source=source)


def _report_graph_assets(
    state: CausalAgentState, facts: Mapping[str, Any],
) -> tuple[dict[str, CausalGraphModel], dict[str, str]]:
    """构建可供草稿选择的真实图资源及仅用于提示词的结果映射。"""
    primary = report_primary_result(facts)
    main = (
        build_time_series_overview(primary)
        if facts.get("discovery_goal") == "time_series"
        else _report_graph_asset(state, facts=facts)
    )
    assets = {main.graph_id: main} if main is not None else {}
    keys = {primary["result_ref"]: main.graph_id} if primary is not None and main is not None else {}
    if facts.get("finalization_status") != "valid" or not facts.get("decision"):
        return assets, keys

    source = "analysis_context" if state.get("report_revision_mode") == "full_regeneration_from_context" else "original"
    supporting_results = [
        result for result in facts.get("results", [])
        if result.get("status") == "valid"
        and result.get("disposition") == "supporting"
        and result.get("causal_effect") is None
        and result.get("ate_check") is None
    ]
    supporting_results.sort(key=lambda result: result["result_ref"])
    for index, result in enumerate(supporting_results, start=1):
        key = f"graph_supporting_{index}"
        time_series = result.get("time_series")
        graph = (
            build_time_series_overview(result, graph_id=key)
            if time_series is not None else _static_report_graph(result, key=key, graph_source=source)
        )
        if graph is None:
            continue
        method = (result.get("method") or {}).get("public_name") or result["algorithm"]
        graph.metadata["report_role"] = "supporting"
        if time_series is None:
            graph.metadata["report_title"] = f"补充因果结构（{method}）"
        else:
            graph.metadata["report_title"] = (
                f"补充时序总览（{method}，滞后 {time_series['tau_min']} 至 {time_series['tau_max']} 步）"
            )
        assets[key] = graph
        keys[result["result_ref"]] = key
    return assets, keys


def _prompt_analysis_facts(
    facts: Dict[str, Any], *, graph_keys: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    """剥离内部原始产物引用、来源摘要和报告模型无需读取的图分数。"""
    projected = copy.deepcopy(facts)
    for result in projected.get("results", []):
        key = (graph_keys or {}).get(result.get("result_ref"))
        if key is not None:
            result["report_graph_asset_key"] = key
        result.pop("raw_result", None)
        if result.get("time_series") is not None:
            result["time_series"]["time_axis"].pop("source_sha256", None)
        graph = result.get("graph")
        if isinstance(graph, dict):
            graph.pop("edge_score_matrix", None)
            graph.pop("score_type", None)
    return projected


def _prompt_json(value: Any) -> str:
    """把结构化提示词输入渲染成稳定的 JSON 文本。

    ChatPromptTemplate 对字典和列表只做 str()，会得到单引号、None 和无缩进的 Python
    字面量；这里统一转成 JSON，和预处理节点的 data_summary 写法保持一致。
    """

    return json.dumps(value, ensure_ascii=False, indent=2)


def _report_metadata_for_prompt(analysis_parameters: Any) -> str:
    """给报告模型的数据概览：规模、列清单和每列的类型与质量标记。

    只保留报告需要的事实，去掉 ``value_counts`` 等取值分布，使提示词长度随列数线性
    增长而不是随每列的取值数量增长。
    """

    return _prompt_json(report_data_metadata(analysis_parameters))


def _report_asset_manifest(assets: dict[str, Any]) -> list[dict[str, str]]:
    """给模型看的资源清单：只有资源键、块类型和简短描述，不含数据点。"""
    manifest: list[dict[str, str]] = []
    for asset_key, asset in assets.items():
        if isinstance(asset, ChartAsset):
            manifest.append(
                {
                    "asset_key": asset_key,
                    "block_type": "chart",
                    "description": describe_chart_asset(asset),
                }
            )
            continue
        algorithm = asset.metadata.get("algorithm") or "未知算法"
        graph_source = asset.metadata.get("graph_source")
        title = asset.metadata.get("report_title") or "主因果图"
        method = f"算法 {algorithm}，来源 {graph_source}" if graph_source else f"算法 {algorithm}"
        manifest.append(
            {
                "asset_key": asset_key,
                "block_type": "causal_graph",
                "description": f"{title}（{method}）",
            }
        )
    return manifest


def _report_evidence_manifest(evidence_refs: list[Any]) -> list[dict[str, str]]:
    """给模型看的证据清单：只有证据 ID 和简短描述。"""
    return [
        {"evidence_id": evidence.evidence_id, "description": evidence.description}
        for evidence in evidence_refs
    ]


def _report_document_from_state(state: CausalAgentState):
    """从 State 读取结构化报告文档；缺失或类型不符时返回 None。"""
    document = state.get("report_document")
    return document if isinstance(document, ReportDocument) else None


def _report_fact_text(value: Any) -> str:
    """Render a short plain-text fact without allowing it to become Markdown syntax."""
    text = " ".join(str(value or "").split()).replace("\\", "\\\\")
    for marker in (chr(96), "*", "_", "{", "}", "[", "]", "(", ")", "#", "+", ".", "!", "|"):
        text = text.replace(marker, "\\" + marker)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _with_dataset_preparation_block(
    draft: ReportDraft,
    facts: Mapping[str, Any],
) -> ReportDraft:
    """Add measured data dimensions and clearly labeled processing declarations."""
    metadata = facts.get("data_metadata")
    preparation = metadata.get("data_preparation") if isinstance(metadata, Mapping) else None
    if not isinstance(preparation, Mapping):
        return draft

    rows = preparation.get("row_count")
    columns = preparation.get("column_count")
    if (
        isinstance(rows, int) and not isinstance(rows, bool)
        and isinstance(columns, int) and not isinstance(columns, bool)
    ):
        size = f"{rows} 行、{columns} 列"
    else:
        size = "未知"
    transformations = preparation.get("transformations")
    transformation_text = "；".join(
        _report_fact_text(item)
        for item in transformations
        if isinstance(item, str) and item.strip()
    ) if isinstance(transformations, (list, tuple)) else ""
    limitations = preparation.get("limitations")
    limitation_text = "；".join(
        _report_fact_text(item)
        for item in limitations
        if isinstance(item, str) and item.strip()
    ) if isinstance(limitations, (list, tuple)) else ""
    lines = [
        "### 数据来源与分析数据",
        "",
        f"- 原始输入文件：{_report_fact_text(preparation.get('source_filename') or '未提供文件名')}",
        f"- 实际分析数据：{_report_fact_text(preparation.get('analysis_filename') or '未知')}（{size}）",
        f"- 记录的观察单位：{_report_fact_text(preparation.get('observation_unit') or '未记录')}",
        f"- 处理摘要（提交记录）：{_report_fact_text(preparation.get('processing_summary') or '未记录')}",
        f"- 声明的转换步骤：{transformation_text or '未记录'}",
        f"- 记录的限制：{limitation_text or '未记录其他限制'}",
    ]
    occupied = {block.id for block in iter_report_blocks(draft.blocks)}
    block_id = "dataset_preparation_summary"
    suffix = 2
    while block_id in occupied:
        block_id = f"dataset_preparation_summary_{suffix}"
        suffix += 1
    block = MarkdownBlock(id=block_id, content="\n".join(lines))
    return draft.model_copy(update={"blocks": [block, *draft.blocks]})


def _report_execution_summary(state: CausalAgentState) -> dict[str, Any]:
    """按真实结果公开数据视图差异、算法状态和报告完整性事实。"""

    facts = build_report_analysis_context(state)
    algorithms: list[dict[str, Any]] = []
    for result in facts.get("results", []):
        view = result.get("data_view") or {}
        algorithms.append(
            {
                "capability_id": result["algorithm"],
                "public_name": (result.get("method") or {}).get("public_name"),
                "status": result["status"], "disposition": result.get("disposition"),
                "sample_count": view.get("row_count"),
                "variable_count": view.get("column_count"),
                "operations": view.get("operations", []),
            }
        )
    decision = facts.get("decision") or {}
    primary_effect = next(
        (result for result in facts.get("results", [])
         if result.get("result_ref") == facts.get("primary_effect_result_ref")
         and result.get("status") == "valid"),
        None,
    )
    return {
        "analysis_outcome": decision.get("outcome"),
        "report_completeness": "complete",
        "finalization_status": facts.get("finalization_status"),
        "algorithms": algorithms,
        "data_views_differ": (facts.get("data_view_comparison") or {}).get("data_views_differ"),
        "analysis_limitations": facts.get("analysis_limitations", []),
        "budget_exhausted": facts.get("budget_exhausted", False),
        **({"discovery_goal": "time_series", "discovery_goal_status": (
            "completed" if report_primary_result(facts) is not None else "incomplete"
        )} if facts.get("discovery_goal") == "time_series" else {}),
        "preliminary_ols": bool(
            (facts.get("analysis_limitations") or facts.get("budget_exhausted"))
            and (primary_effect or {}).get("algorithm") == "causal.backdoor_ols"
        ),
    }


def _report_followup_context(state: CausalAgentState) -> dict[str, str]:
    """报告追问只使用摘要、资源和证据说明，不把图表数据和图模型塞进提示词。"""
    document = _report_document_from_state(state)
    if document is None:
        context = _current_context(state)
        return {
            "report_summary": context_facts_text(context) if context else "",
            "asset_notes": "",
            "source_notes": "",
            "evidence_notes": "",
        }
    asset_notes: list[str] = []
    for asset_key, asset in document.assets.items():
        if isinstance(asset, ChartAsset):
            asset_notes.append(f"- {asset_key}: {describe_chart_asset(asset)}")
        else:
            algorithm = asset.metadata.get("algorithm") or "未知算法"
            asset_notes.append(f"- {asset_key}: 因果图（算法 {algorithm}）")
    source_notes = [
        f"- {source.source_id}: {source.kind} {source.title}"
        + (f" {source.url}" if source.url else "")
        for source in document.sources
    ]
    evidence_notes = [
        f"- {evidence.evidence_id}: {evidence.description}"
        for evidence in document.evidence_refs
    ]
    return {
        "report_summary": report_document_summary(document),
        "asset_notes": "\n".join(asset_notes),
        "source_notes": "\n".join(source_notes),
        "evidence_notes": "\n".join(evidence_notes),
    }


async def report_node(state: CausalAgentState, llm: ChatOpenAI) -> dict:
    """报告模块：生成结构化报告文档。

    模型只产出 ReportDraft（报告标题、块结构、Markdown 文本和资源/证据引用）；
    后端提供实际资源，取用的因果图必须来自本次清单。组装前移除无效或重复的因果图引用，
    再校验其余资源和证据引用；校验失败进入图节点的受控错误路径。
    """
    facts = build_report_analysis_context(state)
    decision = facts.get("decision") or {}
    chart_assets = coerce_chart_assets(state.get("chart_assets"))
    graph_assets, graph_keys = _report_graph_assets(state, facts)
    assets = {**chart_assets, **graph_assets}
    required_graph_key = (
        TIME_SERIES_OVERVIEW_KEY if facts.get("discovery_goal") == "time_series" else REPORT_GRAPH_ASSET_KEY
    )

    regeneration = state.get("report_revision_mode") == "full_regeneration_from_context"
    context = _current_context(state)
    rag_evidence = state.get("deep_agent_rag_evidence")
    web_evidence = state.get("deep_agent_web_evidence")
    file_summary = state.get("file_summary")
    if regeneration:
        rag_evidence = {item["evidence_ref"]: item for item in ((context or {}).get("latest_rag_evidence") or [])}
        web_evidence = {item["evidence_ref"]: item for item in ((context or {}).get("latest_web_evidence") or [])}
        file_summary = {"filename": (context or {}).get("filename")}

    resources = build_report_resources(
        file_summary=file_summary,
        web_search_result=None if regeneration else state.get("web_search_result"),
        rag_evidence=rag_evidence,
        web_evidence=web_evidence,
    )

    system_prompt_template = """
         system role: {system_role}
         #输出语言：{report_language}

         你的任务是根据用户的对话历史和当前状态，生成一份综合、完整的因果领域报告。
         # 当前状态摘要
         1. 预处理结果：{preprocess_summary}
         2. 预处理元数据：{preprocess_meta_data}
         3. 因果分析结果：{causal_analysis_result}
         4. 知识库结果：{knowledge_base_result}
         5. 联网搜索结果：{web_search_result}
         6. 后处理结果：{postprocess_result}
         7. 算法解释补充：{method_context}
         8. 当前分析上下文事实：{analysis_context_facts}

        ## 报告模式
        {revision_instruction}

        ## 因果分析结果解读规则
        - 以统一分析事实中的方法快照、执行状态、输入视图和已通过门禁的选择为准。不得根据名称猜测方法，不得把一种方法的假设套用到另一种方法。
        - 明确说明主结果是谁、selection_rationale、辅助与舍弃结果及其理由、conflicts 和 confidence_basis；没有主结果时说明 no_primary_reason，不能声称不存在因果关系。
        - 所有图边都是本次方法约束下的候选结构。双箭头表示潜在共同原因候选，未证实共同原因；无向边的方向尚未识别。
        - 静态图边数只读取各结果的 edge_counts；directed、undirected、bidirected 分别计数，双箭头只算一条边。文字中的边数与逐边清单必须一致。
        - discovery_goal=time_series 时，primary_graph_result_ref 指向时序结果。根据 time_series 的时间轴、实际时延及原始标记解释发现：同指标跨时刻关系有效，同指标对的多个滞后彼此不同；o-o 是同期未定向，x-x 是同期方向冲突。零滞后不表示即时干预效应；ParCorr 统计量也不是效应。
        - 时序结果的完整关系表由后端插入，不在草稿重复整张表。只概括与问题相关的关系，保留原始方向与时延。有效空结果表示在本次片段、搜索范围和方法条件下未检出；没有合格时序主结果才表示目标未完成，此时静态结果只可作补充。
        - 按 data_view_comparison 说明实际行数、列和处理差异；骨架接近不等于因果方向得到验证，算法结果没有自动合并。
        - 逐边比较以 graph_comparisons 的实际端点、边型和 relation 为准。opposite_direction 才是方向相反；left_only/right_only 是仅一方存在，不能写成反向。
        - 比较中的左右身份固定由 left_algorithm/right_algorithm 指定，不能自行将主结果叫作左侧。各类关系数量只读取 relation_counts，不自行重数清单。
        - decision.conflicts 和取舍理由是模型评估文本，不是另一份图。若其中的边引用与 graph_comparisons 不符，明确说明该表述无法由边表支持，使用实际比较结果解释，不复述错误方向。
        - 区分 checks_performed、assumptions_checked 和 not_checked。结构检查通过不证明统计假设、识别条件或方向正确。
        - 整数不等于计数，低基数不等于业务类别；CSV 推断不是用户确认，测量语义未知时保持未知。
        - 标题、章节名和结论也遵守测量语义边界：只有 user_description 且 user_stated 的语义可以当作用户陈述；未知列不能仅凭文件名或变量名命名为计数、告警次数等业务量。
        - 统计检验限制须依据实际检验方法说明，不把离散列联表的格子频数要求套用于 Fisher-Z；没有执行的适用性诊断只列为未检验事项。
        - PC 算法的一般性质与本次 independence_test 的条件分别解释；若使用 Fisher-Z，不能声称本次检验不受线性或分布条件限制。
        - 没有可引用的知识库或联网证据时只说明缺少证据；除非存在明确失败状态，不得将未执行、未启用或不可用猜测为检索失败。
        - 主图读取 primary_graph_result_ref，主效应只读取 primary_effect_result_ref；旧 primary_result_ref 只是兼容投影。主效应为空时如实说明 effect_status 和 effect_reason。
        - 效应定义只读取 effect_request 和实际结果中的同名定义，不能将每单位系数写成指定区间的变化。
        - 方法比较只读取 effect_comparisons 中 comparable=true 的组，说明差值方向、成对 bootstrap 差值区间及支持诊断。不同源图作为结构敏感性结果分别说明。方法差异不能直接证明非线性，没有业务阈值不能断言实质差异，也不能根据估计器名称替 Agent 选择主结果。
        - effect_difference 的方向是 difference_direction（right_minus_left）；成对差值点值读取 paired_effect_difference，区间读取 difference_ci95，二者方向为 paired_difference_direction（linear_minus_flexible）。两种方向不可混用，不能将 right_minus_left 点值配上 linear_minus_flexible 的区间。缺少成对点值时仅报告已有区间及其方向，不自行填值。
        - 差值区间包含零只表示本次比较未能区分两种估计，不证明线性、方法等价、无设定偏差或无实质偏差；没有业务容忍阈值及相应检验时不能作等价或实质性判断。模型 selection_rationale 或 assessment 若有此推断，应按实际比较事实解释，不能当作已验证结论复述。
        - 每个效应数值都须对应其实际源图与估计器。同一图的两种估计不能计作两张图的效应证据，没有执行估计的图不能算作效应支持。跨图结果同号只描述本次结构敏感性观察，不证明结构正确或效应结论不依赖结构。
        - selection_rationale、assessment、conflicts 和 revision_proposals 都是模型评估文本，Gate 接受不代表这些科学解释已被证明。若其数值、源图或估计器归属与 results 不符，报告必须按 results 更正解释；不能在冲突章节再次复述错误归属。
        - 不同单位的边权不能仅按绝对数值大小判为不合理，必须结合量纲、变量尺度和已知业务约束；没有这些依据时，只能列出尚未检查的尺度与方向假设。
        - analysis_limitations 是程序确认的检查缺口，必须如实说明；预算跳过不是算法执行失败，也不表示检查通过。
          存在检查缺口时，图称为“候选因果结构”，OLS 称为“线性假设下的初步估计”；区间仅反映该模型下的不确定性。

        ## 报告文档结构
        你必须返回一个 JSON 对象，只包含 title 和 blocks 两个字段：
        - title：报告标题。
        - blocks：报告块数组。每个块必须有唯一的 id 和 type，允许的类型只有四种：
          1. section：{{"id": "...", "type": "section", "title": "章节标题", "children": [子块]}}
          2. markdown：{{"id": "...", "type": "markdown", "content": "Markdown 文本", "evidence_refs": []}}
          3. chart：{{"id": "...", "type": "chart", "title": "图表标题", "asset_key": "资源键"}}
          4. causal_graph：{{"id": "...", "type": "causal_graph", "title": "图标题", "asset_key": "资源键"}}

        ## 硬性规则
        - 只有 markdown 块的 content 字段可以包含 Markdown，例如标题、列表、有序列表、表格、引用、代码块、加粗和链接。
        - 禁止生成 HTML 标签、CSS、Base64 图片、图片标签或图表占位符，图表与因果图一律使用资源块表达。
        - chart 和 causal_graph 块的 asset_key 必须来自下面“可用资源”列出的资源键，不得自行编造。
        - markdown 块的 evidence_refs 只能引用下面“可用证据”列出的证据 ID；没有可用证据时请留空数组。
        - 块 id 在整篇报告中必须唯一，使用稳定的英文或拼音短名。
        - 不要重新计算或编造数据，图表数据由系统根据真实数据注入。
        - 有 graph_main 或 time_series_overview 时，必须在合适的章节引用该资源一次。
        - 可按问题选用清单中的补充因果图，每个资源最多引用一次。分析事实中的 report_graph_asset_key 对应实际结果。
        - 解释补充图与主结果的关系，保留不同方法和执行配置之间的区别，不把补充图当作主图。
        - 没有可用因果图资源时，报告只使用正文和实际可用的普通图表。

        ## 可用资源
        {asset_manifest}

        ## 可用证据
        {evidence_manifest}

        ## 报告结构要求
        1. 数据概览：基于数据概览进行总结。
        2. 数据可视化：在合适的位置使用 chart 块展示数据分布，并在图表前后补充文字说明。
           - 如果用户没有提到具体的变量类型，必须包含“可用资源”中的全部图表。
           - 如果用户提到了具体的变量类型，则只包含该类型的图表。
        3. 分析过程：详细描述因果分析的步骤和方法。
        4. 分析结果：总结主要发现和因果关系；当“可用资源”中存在因果图时，使用 causal_graph 块展示。
        """

    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", system_prompt_template),
            MessagesPlaceholder(variable_name="messages"),
        ]
    )

    knowledge_summary = format_rag_summary_for_prompt(
        state.get("knowledge_base_result", {}),
        max_questions=3,
        include_evidence=True
    )
    web_summary = format_web_search_summary_for_prompt(
        state.get("web_search_result", {}),
    )

    # 设置报告输出上限
    report_llm = llm.model_copy(
        update={
            "extra_body": {
                **(llm.extra_body or {}),
                "max_tokens": 32768,
            }
        }
    )
    draft = await ainvoke_structured(
        llm=report_llm,
        schema=ReportDraft,
        prompt=prompt,
        inputs={
            "messages": [message for message in state.get("messages", []) if isinstance(message, HumanMessage)][-1:],
            "preprocess_meta_data": _prompt_json(facts.get("data_metadata", {})),
            "preprocess_summary": "见数据概览和统计检查。",
            "causal_analysis_result": _prompt_json(_prompt_analysis_facts(facts, graph_keys=graph_keys)),
            "knowledge_base_result": knowledge_summary,
            "web_search_result": web_summary,
            "postprocess_result": "主图来自通过门禁的原始算法结果；修订建议不替换图。",
            "method_context": _causal_method_context_for_report(
                facts
            ),
            "report_language": _report_language_instruction(),
            "system_role": causal_report_prompt(),
            "analysis_context_facts": (
                "本次报告只使用上面的统一分析事实，不能从历史报告补充结果。"
            ),
            "revision_instruction": _report_revision_instruction(regeneration),
            "asset_manifest": _prompt_json(_report_asset_manifest(assets)),
            "evidence_manifest": _prompt_json(
                _report_evidence_manifest(resources.evidence_refs)
            ),
        },
        node_name="report",
    )
    draft = _with_dataset_preparation_block(draft, facts)
    blocks = resolve_report_graph_blocks(draft.blocks, graph_assets)
    draft = draft.model_copy(update={"blocks": with_time_series_report_block(
        blocks, discovery_goal=facts.get("discovery_goal"), primary=report_primary_result(facts),
    )})

    document = build_report_document(
        draft,
        assets=assets,
        sources=resources.sources,
        evidence_refs=resources.evidence_refs,
        required_graph_asset_key=required_graph_key,
        analysis_outcome=decision.get("outcome"),
        finalization_status=facts.get("finalization_status"),
        report_mode=(
            "diagnostic"
            if not facts.get("primary_result_ref")
            else "analysis"
        ),
        execution_summary=_report_execution_summary(state),
    )
    return {
        "report_document": document,
        "messages": [
            AIMessage(content="决策：因果分析报告已生成完成。", name="report")
        ],
    }

async def normal_chat_node(state: CausalAgentState,llm: ChatOpenAI) -> dict:
    """
    Represents "正常问答".
    This is for when the agent determines it's a simple chat conversation.
    """
    prompt_template = (
        """
        system role: 你是日常聊天助手，你的任务是根据用户的对话历史，回答用户的问题。
        
        """
    )

    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", prompt_template),
            MessagesPlaceholder(variable_name="messages"),
        ]
    )
    runnable = prompt | llm | StrOutputParser()
    response = await runnable.ainvoke({
        "messages": llm_prompt_messages(state["messages"]),
    })
    # 只返回新消息
    return {"messages": [AIMessage(content=response, name="normal_chat")]}

async def inquiry_answer_node(state: CausalAgentState, llm: ChatOpenAI) -> dict:
    """
    根据当前分析上下文和报告回答用户问题，或转达上下文澄清问题。

    本节点不决定是否重新执行算法，也不修改报告；澄清问题由后端解析结果直接输出，
    不经过模型改写。
    """
    clarification = _clarification_question(state)
    if clarification:
        return {"messages": [AIMessage(content=clarification, name="inquiry_answer")]}
    prompt_template = (
        """
        system role: {system_role}
        # 当前状态摘要
        1. 因果分析结果：{causal_analysis_result}
        2. 知识库结果：{knowledge_base_result}
        3. 联网搜索结果：{web_search_result}
        4. 后处理结果：{postprocess_result}
        5. 报告摘要：{report_summary}
        6. 报告资源说明：{asset_notes}
        7. 报告来源说明：{source_notes}
        8. 报告证据说明：{evidence_notes}
        9. 当前分析上下文事实：{analysis_context_facts}
        
        # 你的任务：根据历史摘要和所有分析结果，回答用户问题
        - 只使用上面列出的事实回答，不要推测没有出现过的因果结论或数值。
        - 不要决定重新执行算法，也不要改写报告正文。
        - 用户的问题：{messages}
        
        """
    )
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", prompt_template),
            MessagesPlaceholder(variable_name="messages"),
        ]
    )
    runnable = prompt | llm | StrOutputParser()
    knowledge_summary = format_rag_summary_for_prompt(
        state.get("knowledge_base_result", {}),
        max_questions=2,
        include_evidence=True
    )
    web_summary = format_web_search_summary_for_prompt(
        state.get("web_search_result", {}),
    )
    followup_context = _report_followup_context(state)
    context = _current_context(state)

    response = await runnable.ainvoke({
        "messages": llm_prompt_messages(state["messages"]),
        "causal_analysis_result": state.get("causal_analysis_result", {}),
        "knowledge_base_result": knowledge_summary,
        "web_search_result": web_summary,
        "postprocess_result": state.get("postprocess_result", {}),
        "report_summary": followup_context["report_summary"],
        "asset_notes": followup_context["asset_notes"],
        "source_notes": followup_context["source_notes"],
        "evidence_notes": followup_context["evidence_notes"],
        "analysis_context_facts": (
            context_facts_text(context) if context else "当前没有已保存的分析上下文。"
        ),
        "system_role": causal_prompt()
    })
    # 只返回新消息
    return {"messages": [AIMessage(content=response, name="inquiry_answer")]}
