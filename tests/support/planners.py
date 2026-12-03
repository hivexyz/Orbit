"""用于验证执行循环的确定性决策器。"""

from orbit.llm.base import Planner


class ScriptPlanner(Planner):
    def __init__(self, actions):
        self.actions = iter(actions)

    async def next_action(self, request, catalog, history):
        return next(self.actions)
