"""模型上下文与完整证据分开：摘要只整理已观察事实，不让模型改写原始记录。"""

import hashlib
import json
from collections import OrderedDict, deque
from typing import Any
from uuid import uuid4

from orbit.config.models import MemoryConfig
from orbit.domain.models import Action, CompletedStep, Error, Evidence, ToolResult
from orbit.domain.tokens import estimate_tokens
from orbit.skills.models import ActiveSkill


def _sources(value: Any, *, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in list(value.items())[:32]:
            if str(key).lower() in {"source", "url", "source_url", "path"} and isinstance(
                item, str
            ):
                found.append(item[:512])
            elif isinstance(item, (dict, list)):
                found.extend(_sources(item, depth=depth + 1))
    elif isinstance(value, list):
        for item in value[:16]:
            found.extend(_sources(item, depth=depth + 1))
    return list(dict.fromkeys(found))[:16]


class ContextManager:
    def __init__(self, config: MemoryConfig | None = None) -> None:
        self.config = config or MemoryConfig()
        self.evidence: deque[Evidence] = deque(maxlen=self.config.max_evidence_entries)
        self.completed: deque[CompletedStep] = deque(maxlen=self.config.max_completed_entries)
        self.completed_total = 0
        self._completed_keys: set[tuple[str, str, tuple[str, ...]]] = set()
        self.recent: deque[dict[str, Any]] = deque(maxlen=self.config.keep_recent)
        self.issues: dict[str, Error] = {}
        self.recovery_hint: dict[str, Any] | None = None
        self.active_skills: dict[str, ActiveSkill] = {}
        self._local_outputs: OrderedDict[str, tuple[Evidence, str]] = OrderedDict()

    def archive(
        self, tool: str, arguments: dict[str, Any], output: Any, *, call_id: str, step: int
    ) -> Evidence:
        serialized = json.dumps(output, ensure_ascii=False, allow_nan=False)
        evidence = Evidence(
            evidence_id="e_" + uuid4().hex,
            tool=tool,
            call_id=call_id,
            step=step,
            output_hash=hashlib.sha256(serialized.encode()).hexdigest(),
            excerpt=serialized[: self.config.observation_chars],
            sources=_sources(arguments) + _sources(output),
        )
        self.evidence.append(evidence)
        self._local_outputs[evidence.evidence_id] = (evidence, serialized)
        while len(self._local_outputs) > self.config.keep_recent:
            self._local_outputs.popitem(last=False)
        return evidence

    def local_evidence(self, evidence_id: str) -> tuple[Evidence, Any] | None:
        stored = self._local_outputs.get(evidence_id)
        return (stored[0], json.loads(stored[1])) if stored else None

    def observe(self, action: Action, result: ToolResult) -> None:
        key = f"{action.kind}:{action.name}"
        if result.ok:
            self.recovery_hint = None
            self.issues.pop(key, None)
            ids = result.evidence_ids or ([result.evidence_id] if result.evidence_id else [])
            if action.kind != "skill":
                self.complete(action.kind, action.name or "", ids)
        elif result.error:
            self.issues[key] = result.error
        output = json.dumps(result.output, ensure_ascii=False, allow_nan=False)
        # 预览截断不改变归档证据；需要全文时通过 evidence 动作按页读取。
        self.recent.append(
            {
                "action": action.model_dump(mode="json"),
                "ok": result.ok,
                "output_preview": output[: self.config.observation_chars],
                "truncated": len(output) > self.config.observation_chars,
                "evidence_id": result.evidence_id,
                "error": result.error.model_dump() if result.error else None,
            }
        )

    def complete(self, kind: str, name: str, evidence_ids: list[str]) -> None:
        key = (kind, name, tuple(evidence_ids))
        if key not in self._completed_keys:
            self._completed_keys.add(key)
            self.completed.append(CompletedStep(kind=kind, name=name, evidence_ids=evidence_ids))
            self.completed_total += 1

    def resolve_transient_issues(self) -> None:
        repair_codes = (
            "INVALID_ARGUMENTS",
            "UNKNOWN_TOOL",
            "UNKNOWN_SKILL",
            "UNKNOWN_WORKFLOW",
            "INVALID_ACTION",
        )
        self.issues = {
            key: value for key, value in self.issues.items() if value.code not in repair_codes
        }

    def resolve_issues(self, keys: list[str], result: ToolResult) -> None:
        if not result.ok:
            return
        recoverable = {
            "MCP_TRANSPORT_ERROR",
            "TOOL_TIMEOUT",
            "CLI_START_FAILED",
            "SKILL_UNAVAILABLE",
            "OUTPUT_LIMIT",
        }
        # 替代动作必须实际成功；权限、业务拒绝及写副作用未知不能由模型声明消除。
        for key in keys:
            if key in self.issues and self.issues[key].code in recoverable:
                del self.issues[key]

    def open_issues(self) -> list[str]:
        return [f"{key}: {error.code} — {error.message}" for key, error in self.issues.items()]

    def render(
        self, remaining_budget: dict[str, Any], *, max_tokens: int | None = None
    ) -> list[dict[str, Any]]:
        limit = min(self.config.max_context_tokens, max_tokens or self.config.max_context_tokens)
        if limit <= 0:
            raise ValueError("上下文可用预算必须大于零")
        payload: dict[str, Any] = {
            "working_summary": {
                "completed_steps": [step.model_dump() for step in self.completed],
                "open_issues": self.open_issues(),
            },
            "recent_observations": list(self.recent),
            "evidence_index": [item.model_dump() for item in self.evidence],
            "remaining_budget": remaining_budget,
            "recovery_hint": self.recovery_hint,
            "active_skills": [skill.model_context() for skill in self.active_skills.values()],
        }
        # 先移除旧观察和索引预览，再减少摘要条目；原始记录继续保留在归档中。
        while estimate_tokens(payload) > limit:
            if len(payload["recent_observations"]) > 1:
                payload["recent_observations"].pop(0)
            elif payload["evidence_index"]:
                payload["evidence_index"].pop(0)
            elif payload["working_summary"]["completed_steps"]:
                payload["working_summary"]["completed_steps"].pop(0)
            elif payload["recent_observations"]:
                payload["recent_observations"].pop(0)
            elif payload["working_summary"]["open_issues"]:
                payload["working_summary"]["open_issues"].pop(0)
            elif payload["recovery_hint"]:
                payload["recovery_hint"] = None
            else:
                # 已激活的 Skill 指令不可静默裁剪，窗口不足时由执行器明确停止。
                raise ValueError("上下文预算不足以保留已激活 Skill 和最小运行状态")
        return [payload]
