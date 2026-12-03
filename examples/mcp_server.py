"""本地 MCP 服务示例，供真实 Streamable HTTP 接入验证。"""

import os

from mcp.server.fastmcp import FastMCP

server = FastMCP(
    "orbit-example", host="127.0.0.1", port=int(os.getenv("PORT", "8001")), stateless_http=True
)


@server.tool()
def add(a: float, b: float) -> dict[str, float]:
    """计算两个数的和。"""
    return {"total": a + b}


if __name__ == "__main__":
    server.run(transport="streamable-http")
