"""无需模型服务的确定性规则路由。"""

from typing import Any

from orbit.config.models import PlannerConfig
from orbit.domain.models import Action, TaskRequest
from orbit.llm.base import Planner, PlanningError


class RulePlanner(Planner):
    def __init__(self, config: PlannerConfig) -> None:
        self.routes = config.routes

    async def next_action(
        self,
        request: TaskRequest,
        catalog: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> Action:
        if history:
            return Action(kind="final", answer="任务已完成")
        skill_names = {entry["name"] for entry in catalog.get("skills", [])}
        allowed = skill_names | {workflow["name"] for workflow in catalog.get("workflows", [])}
        matches = [
            name
            for name, words in self.routes.items()
            if name in allowed and any(word.casefold() in request.task.casefold() for word in words)
        ]
        if len(matches) != 1:
            raise PlanningError("无法唯一确定任务流程，请显式指定 skill 或 tool")
        kind = "skill" if matches[0] in skill_names else "workflow"
        return Action.model_validate(
            {
                "kind": kind,
                "name": matches[0],
                "arguments": {} if kind == "skill" else request.inputs,
            }
        )
