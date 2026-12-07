import asyncio
import json

import httpx

from orbit.domain.models import Principal, TaskRequest, TaskStatus
from orbit.llm.openai import OpenAIPlanner


async def test_model_discovers_activates_and_executes_document_skill(settings):
    from orbit.application.service import TaskService

    service = TaskService(settings)
    calls = []
    body_seen = []

    def respond(request):
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        state = payload["history"][0]
        calls.append(payload)
        if len(calls) == 1:
            assert {entry["name"] for entry in payload["catalog"]["skills"]} == {
                "metric-brief",
                "version-brief",
            }
            assert state["active_skills"] == []
            action = {
                "kind": "tool",
                "name": "activate_skill",
                "arguments": {"name": "metric-brief"},
            }
        else:
            instructions = state["active_skills"][0]["instructions"]
            assert "scripts/read_metrics.py" in instructions
            body_seen.append(instructions)
            if len(calls) == 2:
                action = {
                    "kind": "tool",
                    "name": "read_skill_resource",
                    "arguments": {"name": "metric-brief", "path": "references/format.md"},
                }
            elif len(calls) == 3:
                action = {
                    "kind": "tool",
                    "name": "run_skill_script",
                    "arguments": {
                        "name": "metric-brief",
                        "path": "scripts/read_metrics.py",
                        "arguments": {"path": payload["request"]["inputs"]["path"]},
                    },
                }
            elif len(calls) == 4:
                rows = json.loads(state["recent_observations"][-1]["output_preview"])["rows"]
                action = {"kind": "tool", "name": "metric_summary", "arguments": {"rows": rows}}
            elif len(calls) == 5:
                action = {
                    "kind": "tool",
                    "name": "read_skill_resource",
                    "arguments": {"name": "metric-brief", "path": "assets/report.md"},
                }
            else:
                summary = next(
                    json.loads(entry["output_preview"])
                    for entry in state["recent_observations"]
                    if entry["action"]["name"] == "metric_summary"
                )
                action = {
                    "kind": "final",
                    "answer": f"总计 {summary['total']}，均值 {summary['average']}",
                    "completed": True,
                }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(action, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 50},
            },
        )

    service.agent.planner = OpenAIPlanner(
        settings.planner, "test-key", transport=httpx.MockTransport(respond)
    )
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"),
            TaskRequest(task="生成指标简报", inputs={"path": "examples/data/metrics.csv"}),
        )
        async with asyncio.timeout(3):
            while True:
                record = await service.store.get(task.task_id)
                if record.status in {TaskStatus.SUCCEEDED, TaskStatus.FAILED}:
                    break
                await asyncio.sleep(0.01)
        assert record.status == TaskStatus.SUCCEEDED
        assert record.report.activated_skills == ["metric-brief"]
        assert record.report.answer == "总计 162.0，均值 54.0"
        assert len(calls) == 6
        assert all(body == body_seen[0] for body in body_seen)
        events = await service.store.events(task.task_id)
        assert any(event.event_type == "skill_activated" for event in events)
        assert any(event.event_type == "skill_script_call" for event in events)
        assert not any(event.event_type == "workflow_start" for event in events)
        assert [event.tool for event in events if event.event_type == "tool_call"] == [
            "metric_query",
            "metric_summary",
        ]
    finally:
        await service.stop()


async def test_document_skill_needs_a_model_and_does_not_fall_back_to_workflow(settings):
    from orbit.application.service import TaskService

    service = TaskService(settings)
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"), TaskRequest(task="查询版本", skill="version-brief")
        )
        async with asyncio.timeout(2):
            while True:
                record = await service.store.get(task.task_id)
                if record.status == TaskStatus.FAILED:
                    break
                await asyncio.sleep(0.01)
        assert record.error.code == "MODEL_REQUIRED"
        assert record.report.activated_skills == ["version-brief"]
        assert not any(
            event.event_type == "workflow_start"
            for event in await service.store.events(task.task_id)
        )
    finally:
        await service.stop()
