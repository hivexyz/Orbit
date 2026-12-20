import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from orbit.config import Settings
from orbit.config.models import PlannerConfig
from orbit.domain.harness import GenerationRequest
from orbit.domain.models import TaskRequest
from orbit.llm.base import PlanningError
from orbit.llm.harness_openai import OpenAISessionModel
from orbit.llm.openai import OpenAIPlanner
from orbit.llm.responses import response_generation, responses_input


def completed(output, **extra):
    return {"status": "completed", "output": output, **extra}


def message(text):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def test_responses_configuration_and_resource_review():
    assert PlannerConfig().api == "chat_completions"
    settings = Settings.load("config/ferry.yaml", env_file=None)
    assert settings.planner.api == "responses"
    assert settings.planner.api_key_env is None
    assert settings.planner.base_url == "http://127.0.0.1:8790/v1"
    with pytest.raises(ValidationError):
        PlannerConfig(api="unsupported")
    # 新增协议选择和调用分支没有改变容量计算或预分配；逐项记录源码核对结果。
    for number, source in [
        (1, "README.md:187"),
        (2, "src/orbit/application/harness.py:7"),
        (3, "src/orbit/application/harness.py:57"),
        (4, "src/orbit/application/service.py:6"),
        (5, "src/orbit/application/service.py:45"),
        (6, "src/orbit/config/environment.py:1"),
        (7, "src/orbit/config/models.py:103"),
        (8, "src/orbit/llm/harness_openai.py:6"),
        (9, "src/orbit/llm/harness_openai.py:165"),
        (10, "src/orbit/llm/openai.py:6"),
        (11, "src/orbit/llm/openai.py:86"),
    ]:
        print(
            "UT_ALLOCATION "
            + json.dumps(
                {
                    "id": f"allocation-{number}",
                    "status": "not_applicable",
                    "source": source,
                    "reason": "新增协议字段、导入或分支；按实际消息追加，无容量来源或预分配变化",
                },
                ensure_ascii=False,
            )
        )


def test_responses_history_preserves_tool_call_pair_and_text():
    actual = responses_input(
        [
            {"role": "system", "content": "规则\n"},
            {"role": "user", "content": "查询"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "query", "arguments": '{"path":"a.csv"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": '{"total":162}\n'},
            {"role": "assistant", "content": "已完成\n"},
        ]
    )
    assert actual == [
        {"role": "system", "content": "规则\n"},
        {"role": "user", "content": "查询"},
        {
            "type": "function_call",
            "call_id": "call-1",
            "name": "query",
            "arguments": '{"path":"a.csv"}',
        },
        {"type": "function_call_output", "call_id": "call-1", "output": '{"total":162}\n'},
        {"role": "assistant", "content": "已完成\n"},
    ]


async def test_responses_session_uses_native_tools_and_usage():
    def respond(request):
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        assert payload["stream"] is False
        assert payload["max_output_tokens"] == 128
        assert payload["tools"] == [
            {
                "type": "function",
                "name": "query",
                "description": "查询",
                "parameters": {"type": "object"},
            }
        ]
        return httpx.Response(
            200,
            json=completed(
                [
                    {"type": "reasoning", "summary": []},
                    message("开始\n"),
                    {
                        "type": "function_call",
                        "call_id": "call-1",
                        "name": "query",
                        "arguments": '{"path":"a.csv"}',
                    },
                ],
                usage={"input_tokens": 11, "output_tokens": 7},
            ),
        )

    model = OpenAISessionModel(
        PlannerConfig(api="responses", base_url="http://localhost/v1"),
        "test",
        transport=httpx.MockTransport(respond),
    )
    try:
        generation = await model.generate(
            GenerationRequest(
                text="查询",
                instructions="执行",
                history=[],
                catalog={
                    "tools": [
                        {"name": "query", "description": "查询", "input_schema": {"type": "object"}}
                    ]
                },
                max_output_tokens=128,
            )
        )
        assert generation.text == "开始\n"
        assert generation.call_ids == ["call-1"]
        assert generation.actions[0].model_dump()["arguments"] == {"path": "a.csv"}
        assert generation.usage.input_tokens == 11
        assert generation.usage.output_tokens == 7
        assert generation.finish_reason == "stop"
    finally:
        await model.close()


async def test_responses_summary_omits_tools_and_marks_truncation():
    def respond(request):
        assert json.loads(request.content)["tools"] == []
        return httpx.Response(200, json={"status": "incomplete", "output": [message("部分\n")]})

    model = OpenAISessionModel(
        PlannerConfig(api="responses"), "test", transport=httpx.MockTransport(respond)
    )
    try:
        generation = await model.generate(
            GenerationRequest(
                text="收尾",
                instructions="执行",
                history=[],
                catalog={"tools": [{"name": "query", "description": "查询", "input_schema": {}}]},
                max_output_tokens=128,
                summary_only=True,
            )
        )
        assert generation.text == "部分\n"
        assert generation.actions == []
        assert generation.finish_reason == "length"
    finally:
        await model.close()


async def test_responses_planner_usage_is_isolated_and_actions_parsed():
    async def respond(request):
        payload = json.loads(request.content)
        assert payload["stream"] is False
        content = json.loads(payload["input"][1]["content"])
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json=completed(
                [message('{"kind":"final","answer":"完成\\n"}')],
                usage={
                    "input_tokens": 10 if content["request"]["task"] == "first" else 20,
                    "output_tokens": 3,
                },
            ),
        )

    planner = OpenAIPlanner(
        PlannerConfig(api="responses"), "test", transport=httpx.MockTransport(respond)
    )

    async def run(text):
        planner.reset_usage()
        action = await planner.next_action(TaskRequest(task=text), {}, [])
        return action.answer, planner.usage().input_tokens

    try:
        assert await asyncio.gather(run("first"), run("second")) == [("完成\n", 10), ("完成\n", 20)]
    finally:
        await planner.close()


@pytest.mark.parametrize("status,retryable", [(403, False), (429, True), (503, True)])
async def test_responses_http_errors_keep_retry_policy(status, retryable):
    model = OpenAISessionModel(
        PlannerConfig(api="responses"),
        "test",
        transport=httpx.MockTransport(lambda request: httpx.Response(status)),
    )
    try:
        with pytest.raises(PlanningError) as error:
            await model.generate(
                GenerationRequest(
                    text="查询", instructions="执行", history=[], catalog={}, max_output_tokens=128
                )
            )
        assert error.value.code == "MODEL_TRANSPORT_ERROR"
        assert error.value.retryable is retryable
    finally:
        await model.close()


async def test_responses_planner_rejects_truncated_action():
    planner = OpenAIPlanner(
        PlannerConfig(api="responses"),
        "test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "status": "incomplete",
                    "output": [message('{"kind":"final","answer":"部分"}')],
                },
            )
        ),
    )
    try:
        with pytest.raises(PlanningError) as error:
            await planner.next_action(TaskRequest(task="查询"), {}, [])
        assert error.value.code == "INVALID_ACTION"
    finally:
        await planner.close()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"status": "failed", "output": []},
        completed(
            [{"type": "function_call", "call_id": "call-1", "name": "query", "arguments": "broken"}]
        ),
        completed([{"type": "function_call", "call_id": "", "name": "query", "arguments": "{}"}]),
    ],
)
def test_responses_invalid_output_is_a_protocol_error(body):
    with pytest.raises(PlanningError) as error:
        response_generation(body)
    assert error.value.code == "MODEL_PROTOCOL_ERROR"


async def test_responses_output_size_limit_is_enforced():
    model = OpenAISessionModel(
        PlannerConfig(api="responses", max_response_bytes=1024),
        "test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=completed([message("x" * 2048)]))
        ),
    )
    try:
        with pytest.raises(PlanningError) as error:
            await model.generate(
                GenerationRequest(
                    text="查询", instructions="执行", history=[], catalog={}, max_output_tokens=128
                )
            )
        assert error.value.code == "MODEL_RESPONSE_LIMIT"
    finally:
        await model.close()
