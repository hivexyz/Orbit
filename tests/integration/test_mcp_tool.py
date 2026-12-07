import asyncio
import socket

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from orbit.config.models import ToolConfig
from orbit.tools.mcp import MCPTool


@pytest.fixture
async def mcp_url():
    # 使用真实 TCP 和官方服务端，覆盖初始化、传输、调用及会话关闭。
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.setblocking(False)
    port = listener.getsockname()[1]
    mcp = FastMCP("test", stateless_http=True)

    @mcp.tool()
    def add(a: int, b: int) -> dict[str, int]:
        return {"total": a + b}

    @mcp.tool()
    def fail() -> str:
        raise ValueError("测试业务错误")

    @mcp.tool()
    def large() -> dict[str, str]:
        return {"text": "x" * 3000}

    @mcp.tool()
    def huge() -> dict[str, str]:
        return {"text": "x" * 100000}

    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), log_level="critical"))
    execution = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if execution.done():
                    await execution
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        try:
            async with asyncio.timeout(3):
                await execution
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
            listener.close()


async def test_mcp_executes_real_streamable_http_tool(mcp_url):
    tool = MCPTool(
        ToolConfig(name="add", kind="mcp", description="加法", server_url=mcp_url, tool_name="add")
    )
    result = await tool.execute({"a": 2, "b": 3})
    assert result.ok
    assert result.output == {"total": 5}


@pytest.mark.parametrize(
    "name,error",
    [
        ("fail", "MCP_TOOL_ERROR"),
        ("large", "OUTPUT_LIMIT"),
        ("huge", "OUTPUT_LIMIT"),
    ],
)
async def test_mcp_returns_stable_business_and_size_errors(mcp_url, name, error):
    tool = MCPTool(
        ToolConfig(
            name=name,
            kind="mcp",
            description="测试",
            server_url=mcp_url,
            tool_name=name,
            output_max_bytes=1024,
        )
    )
    result = await tool.execute({})
    assert result.ok is False
    assert result.error.code == error


async def test_mcp_returns_transport_error_for_refused_connection():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    try:
        tool = MCPTool(
            ToolConfig(
                name="add",
                kind="mcp",
                description="测试",
                server_url=f"http://127.0.0.1:{port}/mcp",
                tool_name="add",
            )
        )
        result = await tool.execute({})
        assert result.error.code == "MCP_TRANSPORT_ERROR"
    finally:
        listener.close()


async def test_python_session_runs_real_mcp_and_archives_output(settings, mcp_url):
    from orbit.domain.harness import AgentDefinition, digest
    from orbit.domain.models import Action, Principal
    from orbit.sdk import Harness
    from orbit.tools.base import ToolRegistry
    from tests.integration.test_session_harness import ScriptedModel, final

    registry = ToolRegistry()
    registry.register(
        MCPTool(
            ToolConfig(
                name="add",
                kind="mcp",
                description="加法",
                server_url=mcp_url,
                tool_name="add",
                input_schema={
                    "type": "object",
                    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                    "required": ["a", "b"],
                    "additionalProperties": False,
                },
            )
        )
    )
    model = ScriptedModel(
        [Action(kind="tool", name="add", arguments={"a": 2, "b": 3})], [final("结果为5")]
    )
    async with Harness(settings, model=model, registry=registry) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(name="mcp-agent", instructions="求和", tools=["add"]),
        )
        session = await agent.new_session()
        result = await session.run("计算2+3")
        assert result.turn.status == "completed"
        archived = next(item for item in (await session.state()).history if item.kind == "tool")
        assert archived.result.output == {"total": 5}
        assert archived.output_hash == digest({"total": 5})
