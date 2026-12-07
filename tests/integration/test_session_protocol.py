"""以原生 SSE 协议和实际工具验证模型调用、历史配对与 HTTP 会话边界。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx

from orbit.application.service import TaskService
from orbit.config.models import AuthConfig, CredentialConfig, PlannerConfig
from orbit.domain.harness import Generation, ModelStreamChunk, TurnStatus
from orbit.entrypoints.api import create_app
from orbit.llm.harness_openai import OpenAISessionModel
from tests.integration.test_session_harness import (
    FileTool,
    ScriptedModel,
    create_session,
    final,
    make_harness,
)


def sse(*packets):
    return (
        b"".join(
            b"data: " + json.dumps(packet, ensure_ascii=False).encode() + b"\n\n"
            for packet in packets
        )
        + b"data: [DONE]\n\n"
    )


async def test_native_tool_call_stream_matches_persisted_result(settings, tmp_path):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            body = sse(
                {"choices": [{"index": 0, "delta": {"content": "开始写入"}}]},
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "native-call-1",
                                        "function": {"name": "write_file", "arguments": '{"text":'},
                                    }
                                ]
                            },
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [{"index": 0, "function": {"arguments": '"一"}'}}]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
                {"choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
            )
        else:
            calls = [item for item in payload["messages"] if item.get("tool_calls")]
            results = [item for item in payload["messages"] if item["role"] == "tool"]
            assert calls[0]["tool_calls"][0]["id"] == results[0]["tool_call_id"] == "native-call-1"
            assert json.loads(results[0]["content"])["output"] == {"written": "一"}
            body = sse(
                {"choices": [{"delta": {"content": "写入完成"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 10}},
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    model = OpenAISessionModel(
        PlannerConfig(kind="openai"), "test-key", transport=httpx.MockTransport(handler)
    )
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, model, tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        result = await session.run("写入一")
        assert result.turn.status == TurnStatus.COMPLETED
        assert result.turn.final_output == "写入完成"
        assert result.turn.usage.input_tokens == 70 and result.turn.usage.output_tokens == 30
        assert tool.calls == 1 and tool.path.read_text(encoding="utf-8") == "一"
        events = await harness.store.events(session.id, "alice", limit=100)
        assert [event.data["text"] for event in events if event.kind == "text_delta"] == [
            "开始写入",
            "写入完成",
        ]
        assert requests[0]["stream"] and requests[0]["max_tokens"] == 8192


async def test_session_http_api_runs_and_replays_events(settings):
    service = TaskService(settings)
    service.harness.runtime.model = ScriptedModel([final("第一轮完成")], [final("第二轮完成")])
    app = create_app(settings, service=service)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            response = await client.post(
                "/v1/agents", json={"name": "helper-v1", "instructions": "完成用户任务"}
            )
            assert response.status_code == 201
            session = (await client.post("/v1/sessions", json={"agent": "helper-v1"})).json()
            sid = session["id"]
            response = await client.post(
                f"/v1/sessions/{sid}/turns", json={"text": "第一轮", "submission_id": "submit-1"}
            )
            assert response.status_code == 202
            turn_id = response.json()["turn"]["id"]
            await service.harness.wait(sid, session["owner"], turn_id)
            replay = await client.post(
                f"/v1/sessions/{sid}/turns", json={"text": "第一轮", "submission_id": "submit-1"}
            )
            assert not replay.json()["created"]
            assert replay.json()["turn"]["id"] == turn_id
            conflict = await client.post(
                f"/v1/sessions/{sid}/turns", json={"text": "不同内容", "submission_id": "submit-1"}
            )
            assert conflict.status_code == 409
            state = (await client.get(f"/v1/sessions/{sid}")).json()
            assert state["turn"]["status"] == "completed" and "history" not in state
            first = (await client.get(f"/v1/sessions/{sid}/events")).json()
            assert first["events"][-1]["kind"] == "turn_completed"
            replay_events = await client.get(f"/v1/sessions/{sid}/events?stream=true")
            assert "event: turn_completed" in replay_events.text
            history = (await client.get(f"/v1/sessions/{sid}/history?limit=1")).json()
            assert history["items"][0]["text"] == "第一轮" and history["next_cursor"] == 1
            assert (await client.get("/v1/sessions/missing")).status_code == 404


async def test_event_observer_delivers_delta_before_generation_finishes(settings):
    released = asyncio.Event()

    class StreamingModel:
        async def stream(self, request):
            yield ModelStreamChunk(kind="text_delta", text="正在处理")
            await released.wait()
            yield ModelStreamChunk(kind="generation", generation=Generation(text="已完成"))

        async def generate(self, request):
            return Generation(text="unused")

        async def close(self):
            pass

    async with make_harness(settings, StreamingModel()) as harness:
        session = await create_session(harness)
        await harness.submit(session.id, "alice", "执行", submission_id="stream-1")
        events = []
        async with asyncio.timeout(3):
            async for event in session.events():
                events.append(event)
                if event.kind == "text_delta":
                    assert (await session.state()).turn.status == TurnStatus.RUNNING
                    released.set()
        assert any(event.kind == "turn_completed" for event in events)
        assert events[-1].kind == "turn_completed"


async def test_session_http_controls_skill_schedule_and_close(settings):
    service = TaskService(settings)
    service.harness.runtime.model = ScriptedModel([final("完成")])
    app = create_app(settings, service=service)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            assert (await client.get("/v1/harness")).json()["implementation"] == "python"
            await client.post(
                "/v1/agents",
                json={
                    "name": "controls",
                    "instructions": "执行",
                    "skills": ["version-brief"],
                    "scheduling": True,
                },
            )
            sid = (await client.post("/v1/sessions", json={"agent": "controls"})).json()["id"]
            assert (
                await client.post(
                    f"/v1/sessions/{sid}/skills/version-brief/activate",
                    json={"request_id": "activate"},
                )
            ).status_code == 200
            assert (
                await client.post(
                    f"/v1/sessions/{sid}/skills/version-brief/deactivate",
                    json={"request_id": "deactivate"},
                )
            ).status_code == 200
            due = (datetime.now(UTC) + timedelta(days=1)).isoformat()
            schedule = await client.post(
                f"/v1/sessions/{sid}/schedules",
                json={"request_id": "schedule", "text": "未来任务", "due_at": due},
            )
            assert schedule.status_code == 201
            schedule_id = schedule.json()["id"]
            assert (
                await client.post(
                    f"/v1/sessions/{sid}/schedules/{schedule_id}/cancel",
                    json={"request_id": "cancel-schedule"},
                )
            ).status_code == 200
            turn = (
                await client.post(
                    f"/v1/sessions/{sid}/turns", json={"submission_id": "turn", "text": "执行"}
                )
            ).json()["turn"]
            await service.harness.wait(sid, "local", turn["id"])
            assert (await client.get(f"/v1/sessions/{sid}/budget")).json()["usage"][
                "model_calls"
            ] == 1
            assert (
                await client.post(f"/v1/sessions/{sid}/close", json={"request_id": "close"})
            ).status_code == 200
            assert (
                await client.post(
                    f"/v1/sessions/{sid}/turns",
                    json={"submission_id": "closed-turn", "text": "再执行"},
                )
            ).status_code == 422


async def test_session_http_owner_cannot_read_or_control_other_owner(settings, monkeypatch):
    monkeypatch.setenv("ALICE_TEST_TOKEN", "a" * 40)
    monkeypatch.setenv("BOB_TEST_TOKEN", "b" * 40)
    settings.auth = AuthConfig(
        enabled=True,
        credentials=[
            CredentialConfig(name="alice", token_env="ALICE_TEST_TOKEN"),
            CredentialConfig(name="bob", token_env="BOB_TEST_TOKEN"),
        ],
    )
    app = create_app(settings)
    alice, bob = {"Authorization": "Bearer " + "a" * 40}, {"Authorization": "Bearer " + "b" * 40}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            await client.post(
                "/v1/agents", headers=alice, json={"name": "owned", "instructions": "执行"}
            )
            sid = (
                await client.post("/v1/sessions", headers=alice, json={"agent": "owned"})
            ).json()["id"]
            for path in (
                f"/v1/sessions/{sid}",
                f"/v1/sessions/{sid}/events",
                f"/v1/sessions/{sid}/history",
            ):
                assert (await client.get(path, headers=bob)).status_code == 404
            assert (
                await client.post(
                    f"/v1/sessions/{sid}/close", headers=bob, json={"request_id": "close"}
                )
            ).status_code == 404
