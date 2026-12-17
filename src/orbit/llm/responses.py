"""Responses API 协议转换；调用方继续使用 Orbit 的动作与会话契约。"""

import json
from typing import Any

import httpx

from orbit.config.models import PlannerConfig
from orbit.domain.harness import Generation
from orbit.domain.models import Action, ModelUsage
from orbit.llm.base import PlanningError


def responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message["tool_call_id"],
                    "output": message["content"],
                }
            )
            continue
        if message.get("content"):
            items.append({"role": role, "content": message["content"]})
        for call in message.get("tool_calls", []):
            items.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": call["function"]["name"],
                    "arguments": call["function"]["arguments"],
                }
            )
    return items


def responses_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "function", **tool["function"]} for tool in tools]


def response_generation(body: dict[str, Any]) -> Generation:
    try:
        status = body["status"]
        if status not in {"completed", "incomplete"} or body.get("error"):
            raise PlanningError("模型响应未成功完成", "MODEL_PROTOCOL_ERROR")
        text, actions, ids = [], [], []
        for item in body["output"]:
            if item["type"] == "message":
                for block in item["content"]:
                    if block["type"] == "output_text":
                        text.append(block["text"])
                    elif block["type"] == "refusal":
                        text.append(block["refusal"])
            elif item["type"] == "function_call":
                call_id = item["call_id"]
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 128:
                    raise ValueError("调用 ID 无效")
                actions.append(
                    Action(kind="tool", name=item["name"], arguments=json.loads(item["arguments"]))
                )
                ids.append(call_id)
        count = body.get("usage")
        usage = (
            ModelUsage(input_tokens=count["input_tokens"], output_tokens=count["output_tokens"])
            if count
            else None
        )
        # 截断响应不能被当作任务已完成；保留现有运行时的 length 判定。
        return Generation(
            text="".join(text) or None,
            actions=actions,
            call_ids=ids,
            usage=usage,
            finish_reason="length" if status == "incomplete" else "stop",
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanningError("模型响应不符合 Responses 协议", "MODEL_PROTOCOL_ERROR") from exc


async def request_responses(
    client: httpx.AsyncClient, config: PlannerConfig, payload: dict[str, Any]
) -> Generation:
    try:
        # Ferry 未显式关闭 stream 时可能返回 SSE；当前适配器读取完整 JSON 响应。
        async with client.stream(
            "POST", "responses", json={**payload, "stream": False}
        ) as response:
            response.raise_for_status()
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > config.max_response_bytes:
                    raise PlanningError("模型响应超过大小上限", "MODEL_RESPONSE_LIMIT")
                chunks.append(chunk)
        return response_generation(json.loads(b"".join(chunks)))
    except httpx.HTTPStatusError as exc:
        raise PlanningError(
            "模型服务拒绝请求",
            "MODEL_TRANSPORT_ERROR",
            exc.response.status_code == 429 or exc.response.status_code >= 500,
        ) from exc
    except httpx.HTTPError as exc:
        raise PlanningError("模型传输失败", "MODEL_TRANSPORT_ERROR", True) from exc
    except (TypeError, ValueError) as exc:
        raise PlanningError("模型响应不是有效 JSON", "MODEL_PROTOCOL_ERROR") from exc
