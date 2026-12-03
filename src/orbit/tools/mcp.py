"""通过官方 MCP SDK 调用 Streamable HTTP 服务。"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult

from orbit.config.environment import environment_value
from orbit.domain.models import ToolResult
from orbit.tools.base import Tool


class ResponseBudget:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.received = 0
        self.exceeded = False
        self.exhausted = asyncio.Event()


class BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, budget: ResponseBudget) -> None:
        self.stream = stream
        self.budget = budget

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self.stream:
            self.budget.received += len(chunk)
            if self.budget.received > self.budget.limit:
                self.budget.exceeded = True
                self.budget.exhausted.set()
                raise httpx.ReadError("MCP 响应超过传输预算")
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


class BoundedTransport(httpx.AsyncBaseTransport):
    def __init__(self, budget: ResponseBudget) -> None:
        self.budget = budget
        self.transport = httpx.AsyncHTTPTransport(retries=0)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.transport.handle_async_request(request)
        if response.headers.get("content-encoding", "identity") != "identity":
            # 禁止压缩响应，避免小体积压缩数据在协议解析前无限膨胀。
            await response.aclose()
            raise httpx.ReadError("MCP 不接受压缩响应")
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = BoundedStream(response.stream, self.budget)
        return response

    async def aclose(self) -> None:
        await self.transport.aclose()


class MCPTool(Tool):
    async def _invoke(self, payload: dict[str, Any], budget: ResponseBudget) -> CallToolResult:
        headers = {"Accept-Encoding": "identity"}
        if self.config.bearer_token_env:
            headers["Authorization"] = "Bearer " + environment_value(self.config.bearer_token_env)
        # 会话按调用隔离；上下文的进入和退出始终在同一个协程中完成。
        async with httpx.AsyncClient(
            headers=headers, trust_env=False, transport=BoundedTransport(budget)
        ) as client:
            async with streamable_http_client(self.config.server_url or "", http_client=client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool(self.config.tool_name or "", payload)

    async def execute(self, payload: dict[str, Any]) -> ToolResult:
        # 除工具输出外预留协议开销，所有初始化与调用响应共享一次传输预算。
        budget = ResponseBudget(self.config.output_max_bytes + 65536)
        invocation = asyncio.create_task(self._invoke(payload, budget))
        exhaustion = asyncio.create_task(budget.exhausted.wait())
        try:
            async with asyncio.timeout(self.config.timeout_seconds):
                await asyncio.wait({invocation, exhaustion}, return_when=asyncio.FIRST_COMPLETED)
                # SDK 可能把读取错误交给后台接收器；预算信号直接终止整个调用。
                if budget.exceeded:
                    return ToolResult.failure("OUTPUT_LIMIT", "MCP 响应超过传输预算")
                result = await invocation
            if result.isError:
                return ToolResult.failure("MCP_TOOL_ERROR", "MCP 服务返回工具执行错误")
            output: Any = result.structuredContent
            if output is None:
                output = [item.model_dump(mode="json") for item in result.content]
            if len(json.dumps(output, ensure_ascii=False).encode()) > self.config.output_max_bytes:
                return ToolResult.failure("OUTPUT_LIMIT", "MCP 工具输出超过配置上限")
            return ToolResult(ok=True, output=output)
        except TimeoutError:
            return ToolResult.failure("TOOL_TIMEOUT", "MCP 调用超时", retryable=True)
        except Exception:
            # 传输异常可能携带 URL、请求头，避免把原始异常传给调用方。
            if budget.exceeded:
                return ToolResult.failure("OUTPUT_LIMIT", "MCP 响应超过传输预算")
            return ToolResult.failure(
                "MCP_TRANSPORT_ERROR", "MCP 连接或协议调用失败", retryable=True
            )
        finally:
            invocation.cancel()
            exhaustion.cancel()
            await asyncio.gather(invocation, exhaustion, return_exceptions=True)
