"""错误码决定恢复方向；模型修改动作仍需经过原有权限与参数校验。"""

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from orbit.domain.models import Error, ToolResult


class RecoveryKind(StrEnum):
    STOP = "stop"
    REPAIR = "repair"
    REPLAN = "replan"
    RETRY = "retry"


@dataclass(frozen=True)
class RecoveryDecision:
    kind: RecoveryKind
    instruction: str


class RecoveryPolicy:
    def decide(self, error: Error, *, writable: bool = False) -> RecoveryDecision:
        if writable:
            return RecoveryDecision(RecoveryKind.STOP, "写操作结果可能未知，请核对后再决定下一步。")
        if error.code in {
            "INVALID_ARGUMENTS",
            "UNKNOWN_TOOL",
            "UNKNOWN_SKILL",
            "UNKNOWN_WORKFLOW",
            "INVALID_ACTION",
            "SKILL_NOT_ACTIVE",
            "SKILL_RESOURCE_NOT_FOUND",
        }:
            return RecoveryDecision(
                RecoveryKind.REPAIR, "根据目录和 schema 修正动作，参数需再次校验。"
            )
        if (
            error.code in {"MCP_TRANSPORT_ERROR", "TOOL_TIMEOUT", "MODEL_TRANSPORT_ERROR"}
            and error.retryable
        ):
            return RecoveryDecision(RecoveryKind.RETRY, "允许在剩余预算内重试，保持原始失败记录。")
        if error.code in {
            "CLI_START_FAILED",
            "SKILL_UNAVAILABLE",
            "OUTPUT_LIMIT",
            "MODEL_RESPONSE_LIMIT",
        }:
            return RecoveryDecision(RecoveryKind.REPLAN, "调整参数或选择已有的可用替代工具。")
        return RecoveryDecision(RecoveryKind.STOP, "当前错误无法自动恢复，交付已有结果及失败原因。")


def fingerprint(name: str, arguments: dict[str, Any]) -> str:
    encoded = json.dumps(
        [name, arguments], sort_keys=True, ensure_ascii=False, allow_nan=False
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


class ProgressTracker:
    def __init__(self, max_no_progress: int = 4) -> None:
        self.max_no_progress = max_no_progress
        self.stalled_turns = 0
        self._seen: set[str] = set()

    def observe(
        self,
        name: str,
        arguments: dict[str, Any],
        result: ToolResult,
        *,
        allow_repeated: bool = False,
    ) -> bool:
        key = fingerprint(name, {"arguments": arguments, "output": result.output})
        progressed = result.ok and (allow_repeated or key not in self._seen)
        if progressed:
            self._seen.add(key)
            self.stalled_turns = 0
        else:
            self.stalled_turns += 1
        return progressed

    @property
    def stalled(self) -> bool:
        return self.stalled_turns >= self.max_no_progress
