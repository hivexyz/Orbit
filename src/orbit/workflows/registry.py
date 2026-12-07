"""业务流程注册和唯一性校验。"""

from jsonschema import Draft202012Validator

from orbit.workflows.base import Workflow


class WorkflowRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, Workflow] = {}

    def register(self, skill: Workflow) -> None:
        if skill.name in self._skills:
            raise ValueError(f"Workflow {skill.name} 已注册")
        Draft202012Validator.check_schema(skill.input_schema)
        Draft202012Validator.check_schema(skill.output_schema)
        self._skills[skill.name] = skill

    def get(self, name: str) -> Workflow:
        return self._skills[name]

    def list(self) -> list[Workflow]:
        return list(self._skills.values())
