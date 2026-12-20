"""个人助理的工作上下文视图。

原始对话与工具历史留在账本和 Trace 中，这个模块只生成有预算上限的复盘摘要，
避免把整段历史、旧失败轮次和超长输出再次灌回模型。
"""

from collections.abc import Sequence

from orbit.config.models import MemoryConfig
from orbit.domain.orchestration import ResultArtifact
from orbit.domain.team import TeamJob
from orbit.domain.tokens import estimate_tokens


class TeamContextBuilder:
    def __init__(
        self,
        *,
        keep_recent: int = 5,
        max_result_chars: int = 1200,
        max_request_chars: int = 500,
        max_total_tokens: int = 8192,
    ) -> None:
        self.keep_recent = keep_recent
        self.max_result_chars = max_result_chars
        self.max_request_chars = max_request_chars
        self.max_total_tokens = max_total_tokens

    @classmethod
    def from_memory(cls, memory: MemoryConfig) -> "TeamContextBuilder":
        return cls(
            keep_recent=max(1, memory.keep_recent),
            max_total_tokens=min(8192, max(1024, memory.max_context_tokens // 2)),
        )

    @staticmethod
    def _clip(value: str, limit: int) -> str:
        if len(value) <= limit:
            return value
        return value[: max(0, limit - 1)] + "…"

    def _entry(self, job: TeamJob) -> dict[str, str]:
        artifact = ResultArtifact.from_execution(job.status, job.output, job.error)
        if artifact.status == "completed":
            result = self._clip(artifact.summary, self.max_result_chars)
        else:
            # 失败任务即使保留了上一次的旧输出，也不能把它当作已完成结果送进上下文。
            result = self._clip("未完成：" + (job.error or job.status), 300)
        return {
            "task_id": job.id,
            "request": self._clip(job.text, self.max_request_chars),
            "status": job.status,
            "result": result,
        }

    def build(self, jobs: Sequence[TeamJob]) -> list[dict[str, str]]:
        """只保留有限数量的已结束会话，按时间正序返回，并受总量预算约束。"""
        candidates = [
            job
            for job in jobs
            if job.kind == "conversation" and job.status in {"completed", "failed", "cancelled"}
        ][: self.keep_recent]
        entries = [self._entry(job) for job in reversed(candidates)]
        while entries and sum(estimate_tokens(item) for item in entries) > self.max_total_tokens:
            entries.pop(0)
        return entries
