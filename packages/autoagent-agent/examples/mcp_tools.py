"""Standalone MCP integration example using a local stdio MCP server."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import Client, StdioServerParameters

from autoagent.agent.mcp import load_mcp_tools
from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import ToolSet, tool

_SERVER_SCRIPT = """\
import asyncio
from mcp.server.mcpserver import MCPServer

server = MCPServer("example-server")


@server.tool()
def add(a: int, b: int) -> int:
    \"\"\"Add two integers.\"\"\"
    return a + b


if __name__ == "__main__":
    asyncio.run(server.run_stdio_async())
"""


@tool
def local_upper(text: str) -> str:
    """Convert text to uppercase locally."""
    return text.upper()


async def main() -> None:
    with TemporaryDirectory() as tmp:
        server_path = Path(tmp) / "server.py"
        server_path.write_text(_SERVER_SCRIPT, encoding="utf-8")

        params = StdioServerParameters(
            command=sys.executable,
            args=[str(server_path)],
        )
        async with Client(params) as client:
            discovered = await load_mcp_tools(client, prefix="demo_")
            tools = ToolSet([local_upper, *discovered])
            print("tools:", [definition.name for definition in tools.definitions])

            add_tool = tools.get("demo_add")
            assert add_tool is not None
            result = await add_tool.ainvoke(
                LLMToolCall(
                    call_id="demo-1",
                    name="demo_add",
                    arguments=json.dumps({"a": 19, "b": 23}),
                )
            )
            print("mcp_result:", result.model_dump_json())

            local_tool = tools.get("local_upper")
            assert local_tool is not None
            local_res = await local_tool.ainvoke(
                LLMToolCall(
                    call_id="demo-2",
                    name="local_upper",
                    arguments=json.dumps({"text": "mcp works"}),
                )
            )
            print("local_result:", local_res.model_dump_json())


if __name__ == "__main__":
    asyncio.run(main())
