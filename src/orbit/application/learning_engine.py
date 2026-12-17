"""集中学习引擎契约与默认实现。

学习引擎只读受限 trace 与当前 Skill，输出修订建议或明确返回无需修改/证据不足；
它不能直接写生产配置、修改权限或发布版本。
"""

import json
from typing import Protocol

from orbit.application.skill_packages import apply_edit
from orbit.domain.harness import GenerationRequest
from orbit.domain.learning import LearningDecision, LearningRequest
from orbit.llm.session import AvailableSessionModel, SessionModel

PERMISSION_CODES = frozenset(
    {
        "PERMISSION_DENIED",
        "APPROVAL_DENIED",
        "CAPABILITY_REQUIRED",
        "UNAUTHORIZED",
        "ACCESS_DENIED",
        "AUTHORIZATION_REQUIRED",
        "FORBIDDEN",
    }
)
TRANSIENT_CODES = frozenset(
    {
        "TIMEOUT",
        "MODEL_TIMEOUT",
        "TOOL_TIMEOUT",
        "MODEL_TRANSPORT_ERROR",
        "RATE_LIMIT",
        "TRANSIENT",
        "NETWORK",
        "CONNECTION",
        "SERVICE_UNAVAILABLE",
        "TOOL_OUTCOME_UNKNOWN",
    }
)
METHOD_CODES = frozenset(
    {
        "TOOL_ERROR",
        "INVALID_ARGUMENT",
        "SCHEMA_INVALID",
        "SKILL_INVALID",
        "SKILL_CHANGED",
        "WRONG_APPROACH",
        "VERIFICATION_FAILED",
    }
)


class LearningEngine(Protocol):
    name: str

    async def analyze(self, request: LearningRequest) -> LearningDecision: ...


def _error_codes(payload: dict) -> list[str]:
    codes: list[str] = []
    for key in ("code", "error_code", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            codes.append(value)
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code:
            codes.append(code)
    elif isinstance(error, str) and error:
        codes.append(error)
    return codes


def _event_evidence(request: LearningRequest) -> tuple[list[str], list[str], list[str], list[str]]:
    """返回 (权限错误, 临时错误, 方法错误, 已验证替代方法描述)。"""
    permission: list[str] = []
    transient: list[str] = []
    method: list[str] = []
    alternatives: list[str] = []
    for run in request.runs:
        for event in run.get("events", []):
            if not isinstance(event, dict):
                continue
            payload = event.get("payload") or {}
            if not isinstance(payload, dict):
                payload = {}
            if event.get("kind") == "validated_alternative":
                summary = (
                    payload.get("summary") or payload.get("method") or payload.get("alternative")
                )
                if summary:
                    alternatives.append(str(summary).strip())
            for code in _error_codes(payload):
                if code in PERMISSION_CODES:
                    permission.append(code)
                elif code in TRANSIENT_CODES:
                    transient.append(code)
                elif code in METHOD_CODES or event.get("kind") in {"tool_failed", "error"}:
                    method.append(code)
    return permission, transient, method, alternatives


class HeuristicLearningEngine:
    """确定性学习实现：按明确反馈、重复故障与已验证替代方法提炼修订。"""

    name = "heuristic"

    async def analyze(self, request: LearningRequest) -> LearningDecision:
        permission, transient, method_codes, alternatives = _event_evidence(request)
        corrections: list[str] = []
        feedback_alternatives: list[str] = []
        feedback_categories: list[str] = []
        source_feedback_ids: list[str] = []
        for item in request.feedback:
            if not isinstance(item, dict):
                continue
            category = item.get("category")
            verdict = item.get("verdict")
            comment = str(item.get("comment") or "").strip()
            alternative = str(item.get("alternative") or "").strip()
            if category:
                feedback_categories.append(str(category))
            if verdict == "corrected" or (verdict == "rejected" and category == "method"):
                if comment:
                    corrections.append(comment)
                if alternative:
                    feedback_alternatives.append(alternative)
                source_feedback_ids.append(str(item.get("id") or ""))
            elif category == "method" and (comment or alternative):
                if comment:
                    corrections.append(comment)
                if alternative:
                    feedback_alternatives.append(alternative)
                source_feedback_ids.append(str(item.get("id") or ""))
            elif category == "permission":
                permission.append("PERMISSION_DENIED")
            elif category == "transient":
                transient.append("TRANSIENT")
            if alternative:
                feedback_alternatives.append(alternative)

        has_method_evidence = bool(
            corrections or feedback_alternatives or alternatives or method_codes
        )
        has_permission = bool(permission or "permission" in feedback_categories)
        has_transient = bool(transient or "transient" in feedback_categories)

        if has_method_evidence:
            diagnosis = "method_defect"
        elif has_permission:
            diagnosis = "permission_issue"
        elif has_transient:
            diagnosis = "transient_failure"
        else:
            diagnosis = "none"

        if diagnosis == "permission_issue":
            return LearningDecision(
                outcome="no_change",
                diagnosis="permission_issue",
                reason="缺权限或审批拒绝应走授权流程，不通过修改 Skill 规避。",
            )
        if diagnosis == "transient_failure":
            return LearningDecision(
                outcome="no_change",
                diagnosis="transient_failure",
                reason="临时服务或网络故障应通过执行恢复处理，不形成永久性 Skill 修订。",
            )
        if diagnosis == "none":
            return LearningDecision(
                outcome="no_change",
                diagnosis="none",
                reason="未发现明确的方法缺陷、用户纠正或已验证替代方法，无需修改 Skill。",
            )

        bullets: list[str] = []
        for text in [*corrections, *feedback_alternatives]:
            bullet = text if text.startswith("- ") else f"- {text}"
            if bullet not in bullets:
                bullets.append(bullet)
        for alternative in alternatives:
            bullet = f"- 已验证方法：{alternative}"
            if bullet not in bullets:
                bullets.append(bullet)
        if method_codes:
            unique_codes = sorted(set(method_codes))
            bullets.append(
                "- 避免重复故障："
                + "、".join(unique_codes)
                + "；先核对工具入参与前置条件，写操作结果未知时先核对原系统，不重复执行。"
            )
        for run in request.runs:
            for call in run.get("unknown_tool_calls", []):
                if not isinstance(call, dict):
                    continue
                tool = call.get("tool_name") or "unknown"
                bullet = f"- 调用 {tool} 后缺少结果时保持结果未知，先核对原系统，不能自动重试。"
                if bullet not in bullets:
                    bullets.append(bullet)

        source_run_ids = [
            str(run.get("id")) for run in request.runs if isinstance(run, dict) and run.get("id")
        ][:8]
        source_event_ids: list[str] = []
        for run in request.runs:
            for event in run.get("events", []):
                if not isinstance(event, dict):
                    continue
                if event.get("kind") in {
                    "tool_failed",
                    "error",
                    "validated_alternative",
                    "tool_started",
                }:
                    if event.get("event_id"):
                        source_event_ids.append(str(event["event_id"]))
        source_event_ids = source_event_ids[:32]
        if not bullets or not source_run_ids:
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="method_defect",
                reason="存在方法缺陷信号，但缺少可引用的执行证据或具体修订内容。",
                source_run_ids=source_run_ids,
                source_feedback_ids=source_feedback_ids,
            )
        edit = {"kind": "append_section", "heading": "## 经验修订", "bullets": bullets}
        try:
            revised = apply_edit(request.base_content, edit)
        except ValueError as exc:
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="method_defect",
                reason=f"无法把修订应用到当前 Skill：{exc}",
                source_run_ids=source_run_ids,
                source_feedback_ids=source_feedback_ids,
            )
        if len(revised) > 262144:
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="method_defect",
                reason="修订后的 Skill 正文超过大小上限。",
                source_run_ids=source_run_ids,
                source_feedback_ids=source_feedback_ids,
            )
        return LearningDecision(
            outcome="candidate",
            diagnosis="method_defect",
            reason="根据 trace 与用户反馈补充可复用的操作约束，避免重复方法缺陷。",
            revised_content=revised,
            edit=edit,
            applicability=f"适用于使用 {request.skill_name} 且出现同类方法缺陷的任务。",
            affected_resources=[],
            expected_benefit="减少同类错误复用与人工纠正，保持原有 Skill 行为不变。",
            validation_plan="用问题案例验证修订命中缺陷，再用未参与提炼的典型案例检查原有行为。",
            source_run_ids=source_run_ids,
            source_feedback_ids=[item for item in source_feedback_ids if item],
            source_event_ids=source_event_ids,
            category="method_defect",
        )


class SessionModelLearningEngine:
    """用可替换的普通会话模型生成学习决策；权限、验证和发布仍由确定性代码判断。"""

    name = "model"

    def __init__(self, model: SessionModel, fallback: LearningEngine | None = None) -> None:
        self.model = model
        self.fallback = fallback

    async def analyze(self, request: LearningRequest) -> LearningDecision:
        if isinstance(self.model, AvailableSessionModel) and not self.model.available():
            if self.fallback:
                return await self.fallback.analyze(request)
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="none",
                reason="当前未配置可用模型，无法执行模型学习。",
            )
        data = request.model_dump(mode="json")
        serialized = json.dumps(data, ensure_ascii=False)
        if len(serialized) > 60000:
            serialized = serialized[:60000]
        instructions = (
            "你是 Orbit 的集中学习 Agent。只根据给定的受限 trace、反馈和当前 Skill 正文"
            "判断是否修改。不要扩大权限、不要假设模型自报完成等于业务成功。"
            "返回一个 JSON 对象，字段："
            "outcome（no_change|insufficient_evidence|candidate）、"
            "diagnosis（method_defect|transient_failure|permission_issue|none）、reason、"
            "revised_content（outcome 为 candidate 时为完整新 SKILL.md，否则为 null）、"
            "applicability、expected_benefit、validation_plan、source_run_ids、source_feedback_ids、"
            "source_event_ids、category。区分方法缺陷、临时故障和权限问题。"
        )
        generation = await self.model.generate(
            GenerationRequest(
                text="分析以下学习输入并返回 JSON 决策",
                inputs={"learning_request": serialized},
                instructions=instructions,
                catalog={"skills": [], "tools": []},
                history=[],
                max_output_tokens=4096,
            )
        )
        answer = generation.text
        for action in generation.actions:
            if action.kind == "final" and action.answer:
                answer = action.answer
                break
        if not answer:
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="none",
                reason="模型没有返回可解析的学习决策。",
            )
        try:
            text = answer.strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
            payload = json.loads(text)
            decision = LearningDecision.model_validate(payload)
        except (ValueError, TypeError):
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis="none",
                reason="模型返回的学习决策格式无效。",
            )
        if decision.outcome == "candidate" and not decision.revised_content:
            return LearningDecision(
                outcome="insufficient_evidence",
                diagnosis=decision.diagnosis,
                reason="模型提出候选但没有提供完整修订正文。",
            )
        decision.usage = {
            **(decision.usage or {}),
            "model_actions": len(generation.actions),
            "output_chars": len(answer),
        }
        return decision
