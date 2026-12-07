"""模型上下文视图：压缩只改变视图，原始执行历史保持可回放。"""

import json
from collections.abc import Callable
from typing import Any

from orbit.domain.harness import (
    GenerationRequest,
    HarnessError,
    HistoryItem,
    SessionRecord,
    TurnLimits,
)
from orbit.domain.tokens import estimate_tokens
from orbit.skills.models import ActiveSkill


def history_view(item: HistoryItem, preview_chars: int = 2048) -> dict[str, Any]:
    value = item.model_dump(mode="json")
    if item.text and len(item.text) > 512:
        value["text"] = item.text[:512]
        value["text_truncated"] = True
    if item.result:
        encoded = json.dumps(item.result.output, ensure_ascii=False)
        if len(encoded) > preview_chars:
            value["result"]["output"] = {
                "preview": encoded[:preview_chars],
                "truncated": True,
                "history_sequence": item.sequence,
                "notice": "完整结果保存在原始历史，可通过 read_history 分页读取",
            }
    if len(json.dumps(item.inputs, ensure_ascii=False)) > preview_chars:
        value["inputs"] = {
            "preview": json.dumps(item.inputs, ensure_ascii=False)[:preview_chars],
            "truncated": True,
            "history_sequence": item.sequence,
        }
    return value


def generation_request(
    session: SessionRecord,
    catalog: dict[str, Any],
    max_tokens: int,
    *,
    summary_only: bool = False,
    input_estimate: Callable[[GenerationRequest], int] | None = None,
    extra_context: dict[str, Any] | None = None,
    effective_limits: TurnLimits | None = None,
) -> GenerationRequest:
    turn = session.turn
    assert turn is not None
    limits = effective_limits or session.agent.limits
    remaining = limits.max_output_tokens - turn.usage.output_tokens
    output = min(
        limits.summary_tokens if summary_only else limits.max_output_tokens_per_call,
        remaining if summary_only else remaining - limits.summary_tokens,
    )
    visible = {item["name"] for item in catalog.get("skills", [])}
    skills = [
        ActiveSkill.model_validate(
            {key: value for key, value in skill.items() if key in ActiveSkill.model_fields}
        ).model_context()
        for skill in session.loaded_skills.values()
        if skill["name"] in visible
    ]
    protected = [
        {"sequence": item.sequence, "code": item.result.error.code}
        for item in session.history
        if item.result
        and item.result.error
        and item.result.error.code
        in {"TOOL_OUTCOME_UNKNOWN", "PERMISSION_DENIED", "APPROVAL_DENIED"}
    ]
    context = {
        "summary": session.summary,
        "active_skills": skills,
        "disabled_skills": sorted(
            set(session.disabled_skills)
            | {name for name in session.loaded_skills if name not in visible}
        ),
        "plan": [step.model_dump() for step in session.plan],
        "memory_index": list(session.memories),
        "parent_session_id": session.parent_session_id,
        "children": [child.model_dump(mode="json") for child in session.children],
        "protected_issues": protected,
        "limits": limits.model_dump(),
        "usage": turn.usage.model_dump(),
    }
    context.update(extra_context or {})
    recent = [
        history_view(item) for item in session.history if item.sequence > session.compacted_through
    ]
    request = GenerationRequest(
        text=turn.text,
        inputs=turn.inputs,
        instructions=session.agent.instructions,
        catalog={"tools": [], "skills": []} if summary_only else catalog,
        history=[context, *recent],
        max_output_tokens=max(1, output),
        summary_only=summary_only,
    )

    def size() -> int:
        return (
            input_estimate(request)
            if input_estimate
            else estimate_tokens(request.model_dump()) + 128
        )

    facts: list[dict[str, Any]] = json.loads(session.summary) if session.summary else []
    while size() > max_tokens and len(recent) > 1:
        removed = recent.pop(0)
        facts.append(
            {
                "sequence": removed["sequence"],
                "kind": removed["kind"],
                "text": (removed.get("text") or "")[:256],
                "call_id": removed.get("call_id"),
                "tool": removed["action"]["name"] if removed.get("action") else None,
                "output_preview": json.dumps(removed["result"]["output"], ensure_ascii=False)[:512]
                if removed.get("result")
                else None,
                "inputs_preview": json.dumps(removed.get("inputs", {}), ensure_ascii=False)[:256],
                "ok": removed["result"]["ok"] if removed.get("result") else None,
            }
        )
        session.compacted_through = removed["sequence"]
        # 摘要只来自已保存事实；未解决的关键错误由 protected_issues 独立保留。
        session.summary = json.dumps(facts[-32:], ensure_ascii=False)
        context["summary"] = session.summary
        request.history = [context, *recent]
    while size() > max_tokens and facts:
        facts.pop(0)
        session.summary = json.dumps(facts, ensure_ascii=False)
        context["summary"] = session.summary
        request.history = [context, *recent]
    if size() > max_tokens:
        raise HarnessError("MODEL_CONTEXT_LIMIT", "指令、工具目录和最小上下文超过预算")
    return request
