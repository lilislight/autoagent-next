"""Real-server and contract tests for AutoAgent Agent MCP integration."""

from __future__ import annotations

import asyncio
import base64
import builtins
import importlib.util
import json
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMToolCall,
    TextContent,
    VideoContent,
)
from autoagent.agent.tools import (
    ToolDecision,
    ToolOperation,
    ToolSet,
    evaluate_tool_policy,
    tool,
)

_HAS_MCP = all(
    importlib.util.find_spec(pkg) is not None
    for pkg in ("mcp", "jsonschema", "referencing")
)
_REQUIRES_MCP = pytest.mark.skipif(
    not _HAS_MCP, reason="optional 'mcp' extra is not installed"
)

_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
).decode("ascii")
_WAV_B64 = base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE").decode("ascii")
_MP4_B64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii")
_PDF_B64 = base64.b64encode(b"%PDF-1.7\nhello").decode("ascii")

_STDIO_SERVER_CODE = """\
import asyncio
from mcp.server.mcpserver import MCPServer

server = MCPServer("stdio-demo")


@server.tool()
def multiply(a: int, b: int) -> int:
    \"\"\"Multiply two integers.\"\"\"
    return a * b


@server.tool()
def greet(name: str) -> str:
    \"\"\"Return a greeting.\"\"\"
    return f"Hello, {name}!"


if __name__ == "__main__":
    asyncio.run(server.run_stdio_async())
"""


def test_lazy_imports_and_missing_extra_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    # Importing the top-level package or mcp module must not eagerly import mcp/jsonschema/referencing.
    code = (
        "import sys\n"
        "import autoagent.agent\n"
        "assert 'autoagent.agent.mcp' not in sys.modules\n"
        "import autoagent.agent.mcp\n"
        "for mod in ('mcp', 'jsonschema', 'referencing'):\n"
        "    assert mod not in sys.modules, f'eagerly imported {mod}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Missing optional dependencies raise a clear ImportError pointing to autoagent-agent[mcp].
    from autoagent.agent.mcp import MCPTool, load_mcp_tools

    real_import = builtins.__import__

    def block_mcp(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.split(".", 1)[0] in {"mcp", "jsonschema", "referencing"}:
            raise ImportError(f"blocked {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_mcp)
    with pytest.raises(ImportError, match=r"autoagent-agent\[mcp\]"):
        MCPTool(object(), object())  # type: ignore[arg-type]
    with pytest.raises(ImportError, match=r"autoagent-agent\[mcp\]"):
        asyncio.run(load_mcp_tools(object()))  # type: ignore[arg-type]


@asynccontextmanager
async def _run_uvicorn(app: Any):
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                await task
            await asyncio.sleep(0.01)
        yield port
    finally:
        server.should_exit = True
        await task
        sock.close()


@_REQUIRES_MCP
async def test_real_stdio_server_discovery_invocation_toolset_and_lifecycle(
    tmp_path: Path,
) -> None:
    from mcp import Client, StdioServerParameters

    from autoagent.agent.mcp import load_mcp_tools

    script = tmp_path / "stdio_server.py"
    script.write_text(_STDIO_SERVER_CODE, encoding="utf-8")

    @tool
    def local_ping() -> str:
        """Local tool combined with MCP tools."""
        return "pong"

    params = StdioServerParameters(command=sys.executable, args=[str(script)])
    async with Client(params) as client:
        discovered = await load_mcp_tools(client, prefix="demo_")
        assert [item.definition.name for item in discovered] == [
            "demo_multiply",
            "demo_greet",
        ]
        assert [item.remote_name for item in discovered] == ["multiply", "greet"]

        tools = ToolSet([local_ping, *discovered])
        mul = tools.get("demo_multiply")
        assert mul is not None
        res = await mul.ainvoke(
            LLMToolCall(
                call_id="call-stdio-1",
                name="demo_multiply",
                arguments='{"a": 6, "b": 7}',
            )
        )
        assert not res.is_error
        assert res.call_id == "call-stdio-1" and res.name == "demo_multiply"
        assert isinstance(res.content[0], TextContent) and res.content[0].text == "42"
        assert res.native is not None
        assert res.native["mcp"]["structuredContent"] == {"result": 42}

        # Removing a tool from ToolSet does not close the borrowed client.
        tools.remove("demo_multiply")
        greet = tools.get("demo_greet")
        assert greet is not None
        res2 = await greet.ainvoke(
            LLMToolCall(
                call_id="call-stdio-2",
                name="demo_greet",
                arguments='{"name": "AutoAgent"}',
            )
        )
        assert not res2.is_error
        assert isinstance(res2.content[0], TextContent)
        assert res2.content[0].text == "Hello, AutoAgent!"

    # After the caller closes the client, invoking the stale tool returns is_error=True
    # without auto-reconnecting.
    after_close = await greet.ainvoke(
        LLMToolCall(
            call_id="call-after-close",
            name="demo_greet",
            arguments='{"name": "Closed"}',
        )
    )
    assert after_close.is_error
    assert after_close.call_id == "call-after-close"
    assert after_close.name == "demo_greet"


@_REQUIRES_MCP
async def test_real_streamable_http_and_sse_multi_connection_and_refresh() -> None:
    from mcp import Client
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.mcpserver import MCPServer

    from autoagent.agent.mcp import MCPTool, load_mcp_tools

    http_srv = MCPServer("http-demo")

    @http_srv.tool()
    def add(a: int, b: int) -> int:
        return a + b

    @http_srv.tool()
    def echo(text: str) -> str:
        return text

    sse_srv = MCPServer("sse-demo")

    @sse_srv.tool()
    def sub(a: int, b: int) -> int:
        return a - b

    async with (
        _run_uvicorn(http_srv.streamable_http_app()) as http_port,
        _run_uvicorn(sse_srv.sse_app()) as sse_port,
    ):
        http_url = f"http://127.0.0.1:{http_port}/mcp"
        sse_url = f"http://127.0.0.1:{sse_port}/sse"

        async with Client(streamable_http_client(http_url)) as http_client:
            http_tools = await load_mcp_tools(http_client, prefix="http_")

            # Second independent connection over legacy SSE.
            async with Client(sse_client(sse_url)) as sse_client_inst:
                sse_tools = await load_mcp_tools(sse_client_inst, prefix="sse_")
                combined = ToolSet([*http_tools, *sse_tools])

                # Concurrent calls on the same Streamable HTTP connection plus SSE call.
                r1, r2, r3 = await asyncio.gather(
                    combined.get("http_add").ainvoke(  # type: ignore[union-attr]
                        LLMToolCall(
                            call_id="h1", name="http_add", arguments='{"a": 10, "b": 5}'
                        )
                    ),
                    combined.get("http_echo").ainvoke(  # type: ignore[union-attr]
                        LLMToolCall(
                            call_id="h2",
                            name="http_echo",
                            arguments='{"text": "concurrent"}',
                        )
                    ),
                    combined.get("sse_sub").ainvoke(  # type: ignore[union-attr]
                        LLMToolCall(
                            call_id="s1", name="sse_sub", arguments='{"a": 10, "b": 4}'
                        )
                    ),
                )
                assert not r1.is_error and r1.content[0].text == "15"  # type: ignore[union-attr]
                assert not r2.is_error and r2.content[0].text == "concurrent"  # type: ignore[union-attr]
                assert not r3.is_error and r3.content[0].text == "6"  # type: ignore[union-attr]

                # Name collisions are rejected by ToolSet.
                raw_http_tools = await load_mcp_tools(http_client)
                alias_conflict = MCPTool(
                    http_client,
                    (await http_client.list_tools()).tools[0],
                    name="sse_sub",
                )
                with pytest.raises(ValueError, match="Duplicate tool name"):
                    combined.add(alias_conflict)
                assert [t.definition.name for t in raw_http_tools] == ["add", "echo"]

            # Closing SSE connection does not affect the still-open Streamable HTTP connection.
            still_ok = await http_tools[0].ainvoke(
                LLMToolCall(call_id="h3", name="http_add", arguments='{"a": 1, "b": 2}')
            )
            assert not still_ok.is_error and still_ok.content[0].text == "3"  # type: ignore[union-attr]

            # External refresh replaces tools in ToolSet cleanly.
            refreshed = await load_mcp_tools(http_client, prefix="http_")
            combined.remove("http_add")
            combined.add(refreshed[0])
            res_refreshed = await combined.get("http_add").ainvoke(  # type: ignore[union-attr]
                LLMToolCall(
                    call_id="h4", name="http_add", arguments='{"a": 20, "b": 22}'
                )
            )
            assert not res_refreshed.is_error and res_refreshed.content[0].text == "42"  # type: ignore[union-attr]


@_REQUIRES_MCP
async def test_pagination_empty_duplicate_cursor_and_discovery_errors() -> None:
    from mcp.types import ListToolsResult
    from mcp.types import Tool as RemoteTool

    from autoagent.agent.mcp import load_mcp_tools

    def make_tool(name: str) -> RemoteTool:
        return RemoteTool(
            name=name,
            description=f"Tool {name}",
            input_schema={"type": "object", "properties": {}},
        )

    class PagedClient:
        def __init__(self, pages: dict[str | None, ListToolsResult]) -> None:
            self.pages = pages
            self.cursors: list[str | None] = []

        async def list_tools(self, *, cursor: str | None = None) -> ListToolsResult:
            self.cursors.append(cursor)
            return self.pages[cursor]

    # 1. Multi-page discovery preserves order and prefix.
    paged = PagedClient(
        {
            None: ListToolsResult(tools=[make_tool("alpha")], next_cursor="p2"),
            "p2": ListToolsResult(tools=[make_tool("beta")], next_cursor="p3"),
            "p3": ListToolsResult(tools=[make_tool("gamma")], next_cursor=None),
        }
    )

    def unmatched(ctx):
        return None

    def ask(ctx):
        return ToolDecision(action="ask")

    loaded = await load_mcp_tools(
        paged,  # type: ignore[arg-type]
        prefix="srv_",
        policies=(policy for policy in [unmatched]),
        default_policy=ask,
    )
    assert [t.definition.name for t in loaded] == ["srv_alpha", "srv_beta", "srv_gamma"]
    assert [t.remote_name for t in loaded] == ["alpha", "beta", "gamma"]
    assert paged.cursors == [None, "p2", "p3"]
    for item in loaded:
        assert item.policies == [unmatched]
        call = LLMToolCall(call_id="c", name=item.definition.name, arguments="{}")
        assert (await evaluate_tool_policy(item, call)).action == "ask"
    loaded[0].policies.append(lambda ctx: ToolDecision(action="deny"))
    loaded[0].default_policy = None
    assert all(
        item.policies == [unmatched] and item.default_policy is ask
        for item in loaded[1:]
    )

    from autoagent.agent.mcp import MCPTool

    direct = MCPTool(
        paged,  # type: ignore[arg-type]
        make_tool("direct"),
        policies=[unmatched],
        operation_resolver=lambda args, ctx: [ToolOperation(action="read")],
        default_policy=lambda ctx: ToolDecision(
            action="deny", reason=ctx.operations[0].action
        ),
    )
    call = LLMToolCall(call_id="c", name="direct", arguments="{}")
    assert await evaluate_tool_policy(direct, call) == ToolDecision(
        action="deny", reason="read"
    )

    # 2. Empty tool list returns [].
    empty_client = PagedClient({None: ListToolsResult(tools=[], next_cursor=None)})
    assert await load_mcp_tools(empty_client) == []  # type: ignore[arg-type]

    # 3. Duplicate cursor (loop) fails explicitly rather than hanging or returning partial list.
    loop_client = PagedClient(
        {
            None: ListToolsResult(tools=[make_tool("a")], next_cursor="c1"),
            "c1": ListToolsResult(tools=[make_tool("b")], next_cursor="c2"),
            "c2": ListToolsResult(tools=[make_tool("c")], next_cursor="c1"),
        }
    )
    with pytest.raises(RuntimeError, match="duplicate pagination cursor"):
        await load_mcp_tools(loop_client)  # type: ignore[arg-type]

    # 4. Discovery error propagates directly.
    class FailingClient:
        async def list_tools(self, *, cursor: str | None = None) -> ListToolsResult:
            raise ConnectionError("server unreachable")

    with pytest.raises(ConnectionError, match="server unreachable"):
        await load_mcp_tools(FailingClient())  # type: ignore[arg-type]


@_REQUIRES_MCP
async def test_schema_validation_offline_refs_policy_errors_and_cancellation() -> None:
    from mcp.shared.exceptions import MCPError
    from mcp.types import CallToolResult
    from mcp.types import TextContent as MCPTextContent
    from mcp.types import Tool as RemoteTool

    from autoagent.agent.mcp import MCPTool

    class RecordingClient:
        def __init__(self, handler: Any) -> None:
            self.calls: list[tuple[str, dict[str, Any] | None]] = []
            self._handler = handler

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None
        ) -> CallToolResult:
            self.calls.append((name, arguments))
            return await self._handler(name, arguments)

    complex_schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "$defs": {
            "tag": {"type": "string", "enum": ["alpha", "beta"]},
        },
        "properties": {
            "count": {"type": "integer", "default": 99},
            "tag": {"$ref": "#/$defs/tag"},
            "choice": {
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "integer"}},
                ]
            },
        },
        "required": ["tag"],
    }
    schema_snapshot = deepcopy(complex_schema)
    remote_tool = RemoteTool(
        name="remote_op",
        description="Complex schema tool",
        input_schema=complex_schema,
    )

    async def ok_handler(name: str, args: dict[str, Any] | None) -> CallToolResult:
        return CallToolResult(
            content=[MCPTextContent(type="text", text=json.dumps(args))]
        )

    client = RecordingClient(ok_handler)
    mcp_tool = MCPTool(client, remote_tool, name="local_op")  # type: ignore[arg-type]

    # Schema is preserved verbatim and original remote_tool.input_schema is not mutated.
    assert mcp_tool.definition.parameters == schema_snapshot
    assert remote_tool.input_schema == schema_snapshot
    assert mcp_tool.remote_name == "remote_op"

    # Valid call preserves extra keys/null/arrays, does NOT inject default 'count', does NOT coerce.
    valid_call = LLMToolCall(
        call_id="c1",
        name="local_op",
        arguments='{"tag": "alpha", "choice": [1, 2], "extra": null}',
    )
    parsed = mcp_tool.parse_arguments(valid_call)
    assert parsed == {"tag": "alpha", "choice": [1, 2], "extra": None}
    assert "count" not in parsed

    # Policy integration via evaluate_tool_policy works out of the box.
    mcp_tool.operation_resolver = lambda args, ctx: [
        ToolOperation(action="mcp.call", resource=str(args["tag"]))
    ]
    mcp_tool.policies.append(
        lambda ctx: ToolDecision(
            action="ask", reason=f"tag={ctx.operations[0].resource}"
        )
    )
    decision = await evaluate_tool_policy(mcp_tool, valid_call)
    assert decision == ToolDecision(action="ask", reason="tag=alpha")

    # ainvoke does not implicitly run policy; invokes remote_name with original dict.
    ok_res = await mcp_tool.ainvoke(valid_call)
    assert not ok_res.is_error
    assert client.calls == [
        ("remote_op", {"tag": "alpha", "choice": [1, 2], "extra": None})
    ]

    # Invalid inputs fail locally without calling the remote server.
    bad_calls = [
        LLMToolCall(call_id="b1", name="wrong_name", arguments='{"tag": "alpha"}'),
        LLMToolCall(call_id="b2", name="local_op", arguments="{bad json"),
        LLMToolCall(call_id="b3", name="local_op", arguments="[1, 2]"),
        LLMToolCall(
            call_id="b4", name="local_op", arguments='{"tag": "alpha", "tag": "beta"}'
        ),
        LLMToolCall(
            call_id="b5", name="local_op", arguments='{"tag": "alpha", "x": NaN}'
        ),
        LLMToolCall(
            call_id="b6", name="local_op", arguments='{"tag": "alpha", "x": Infinity}'
        ),
        LLMToolCall(
            call_id="b7",
            name="local_op",
            arguments='{"tag": "alpha", "count": "42"}',  # No coercion!
        ),
        LLMToolCall(call_id="b8", name="local_op", arguments='{"tag": "unknown"}'),
        LLMToolCall(call_id="b9", name="local_op", arguments="{}"),
    ]
    for bad in bad_calls:
        with pytest.raises((ValueError, json.JSONDecodeError)):
            mcp_tool.parse_arguments(bad)
        err_res = await mcp_tool.ainvoke(bad)
        assert err_res.is_error and err_res.call_id == bad.call_id
    assert len(client.calls) == 1  # Zero remote calls for invalid arguments.

    # additionalProperties: false is respected when declared by remote schema.
    strict_tool = MCPTool(
        client,  # type: ignore[arg-type]
        RemoteTool(
            name="strict",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
    )
    strict_bad = LLMToolCall(
        call_id="s1", name="strict", arguments='{"a": "ok", "extra": 1}'
    )
    with pytest.raises(ValueError, match="Invalid tool arguments"):
        strict_tool.parse_arguments(strict_bad)

    # External $ref fails offline without network access and without calling remote tool.
    ext_tool = MCPTool(
        client,  # type: ignore[arg-type]
        RemoteTool(
            name="ext_ref",
            input_schema={
                "type": "object",
                "properties": {"x": {"$ref": "https://example.invalid/schema.json"}},
            },
        ),
    )
    ext_call = LLMToolCall(call_id="e1", name="ext_ref", arguments='{"x": 1}')
    with pytest.raises(ValueError, match="unresolvable schema reference"):
        ext_tool.parse_arguments(ext_call)
    ext_res = await ext_tool.ainvoke(ext_call)
    assert ext_res.is_error
    assert len(client.calls) == 1

    # RPC error returns is_error=True with code/message and does NOT retry.
    async def rpc_fail(name: str, args: dict[str, Any] | None) -> CallToolResult:
        raise MCPError(-32602, "bad remote params")

    fail_client = RecordingClient(rpc_fail)
    fail_tool = MCPTool(
        fail_client, RemoteTool(name="f", input_schema={"type": "object"})
    )  # type: ignore[arg-type]
    rpc_res = await fail_tool.ainvoke(
        LLMToolCall(call_id="r1", name="f", arguments="{}")
    )
    assert rpc_res.is_error and "-32602" in rpc_res.content[0].text  # type: ignore[union-attr]
    assert "bad remote params" in rpc_res.content[0].text  # type: ignore[union-attr]
    assert len(fail_client.calls) == 1

    # HTTP status error does not leak request headers/tokens into model-visible text.
    import httpx2

    async def http_fail(name: str, args: dict[str, Any] | None) -> CallToolResult:
        req = httpx2.Request(
            "POST",
            "https://mcp.example.test/mcp",
            headers={"Authorization": "Bearer super-secret-token"},
        )
        resp = httpx2.Response(401, request=req, text="secret-body-detail")
        raise httpx2.HTTPStatusError(
            "401 Bearer super-secret-token", request=req, response=resp
        )

    http_err_tool = MCPTool(
        RecordingClient(http_fail),  # type: ignore[arg-type]
        RemoteTool(name="h", input_schema={"type": "object"}),
    )
    http_res = await http_err_tool.ainvoke(
        LLMToolCall(call_id="r2", name="h", arguments="{}")
    )
    assert http_res.is_error
    assert "401" in http_res.content[0].text  # type: ignore[union-attr]
    assert "super-secret-token" not in http_res.content[0].text  # type: ignore[union-attr]
    assert "secret-body-detail" not in http_res.content[0].text  # type: ignore[union-attr]

    # Cancellation propagates directly rather than being converted to LLMToolResult.
    started = asyncio.Event()

    async def slow_handler(name: str, args: dict[str, Any] | None) -> CallToolResult:
        started.set()
        await asyncio.sleep(30)
        return CallToolResult(content=[])

    slow_client = RecordingClient(slow_handler)
    slow_tool = MCPTool(
        slow_client, RemoteTool(name="slow", input_schema={"type": "object"})
    )  # type: ignore[arg-type]
    task = asyncio.create_task(
        slow_tool.ainvoke(LLMToolCall(call_id="k1", name="slow", arguments="{}"))
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@_REQUIRES_MCP
async def test_result_content_conversion_all_variants_and_structured_content() -> None:
    from mcp.types import (
        Annotations,
        BlobResourceContents,
        CallToolResult,
        EmbeddedResource,
        ResourceLink,
        TextResourceContents,
    )
    from mcp.types import AudioContent as MCPAudioContent
    from mcp.types import ImageContent as MCPImageContent
    from mcp.types import TextContent as MCPTextContent
    from mcp.types import Tool as RemoteTool

    from autoagent.agent.mcp import MCPTool

    class FixedResultClient:
        def __init__(self, result: Any) -> None:
            self.result = result

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None
        ) -> Any:
            return self.result

    remote = RemoteTool(name="demo", input_schema={"type": "object"})
    call = LLMToolCall(call_id="conv-1", name="demo", arguments="{}")

    # 1. Mixed multimodal, embedded text/image/audio/video/binary, resource_link, structuredContent.
    mixed = CallToolResult(
        content=[
            MCPTextContent(
                type="text",
                text="hello",
                annotations=Annotations(audience=["user"]),
                meta={"trace": "t1"},
            ),
            MCPImageContent(type="image", data=_PNG_B64, mime_type="image/png"),
            MCPAudioContent(type="audio", data=_WAV_B64, mime_type="audio/wav"),
            EmbeddedResource(
                type="resource",
                resource=TextResourceContents(
                    uri="file:///docs/readme.md",
                    mime_type="text/markdown",
                    text="# Readme",
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///img/pic.png",
                    mime_type="image/png",
                    blob=_PNG_B64,
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///audio/clip.wav",
                    mime_type="audio/wav",
                    blob=_WAV_B64,
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///video/clip.mp4",
                    mime_type="video/mp4",
                    blob=_MP4_B64,
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///docs/report.pdf",
                    mime_type="application/pdf",
                    blob=_PDF_B64,
                ),
            ),
            ResourceLink(
                type="resource_link",
                name="spec",
                uri="https://invalid.example.test/never-fetched.pdf",
                mime_type="application/pdf",
                description="Spec document",
            ),
        ],
        structured_content={"status": "ok"},
        meta={"serverTag": "v2"},
    )
    res = await MCPTool(FixedResultClient(mixed), remote).ainvoke(call)  # type: ignore[arg-type]
    assert not res.is_error and res.call_id == "conv-1" and res.name == "demo"
    assert len(res.content) == 9

    assert isinstance(res.content[0], TextContent) and res.content[0].text == "hello"
    assert res.content[0].native is not None
    assert res.content[0].native["annotations"] == {"audience": ["user"]}
    assert res.content[0].native["_meta"] == {"trace": "t1"}

    assert isinstance(res.content[1], ImageContent) and res.content[1].data == _PNG_B64
    assert isinstance(res.content[2], AudioContent) and res.content[2].data == _WAV_B64

    assert isinstance(res.content[3], TextContent) and res.content[3].text == "# Readme"
    assert res.content[3].native is not None
    assert res.content[3].native["resource"]["uri"] == "file:///docs/readme.md"  # type: ignore[index]
    assert "text" not in res.content[3].native["resource"]  # type: ignore[operator]

    assert (
        isinstance(res.content[4], ImageContent)
        and res.content[4].mime_type == "image/png"
    )
    assert res.content[4].native is not None
    assert res.content[4].native["resource"]["uri"] == "file:///img/pic.png"  # type: ignore[index]
    assert "blob" not in res.content[4].native["resource"]  # type: ignore[operator]
    assert (
        isinstance(res.content[5], AudioContent)
        and res.content[5].mime_type == "audio/wav"
    )
    assert (
        isinstance(res.content[6], VideoContent)
        and res.content[6].mime_type == "video/mp4"
    )

    # Unsupported binary blob does not put raw base64 into text, but preserves original data in native.
    assert isinstance(res.content[7], TextContent)
    assert "application/pdf" in res.content[7].text
    assert _PDF_B64 not in res.content[7].text
    assert res.content[7].native is not None
    assert res.content[7].native["resource"]["blob"] == _PDF_B64  # type: ignore[index]

    # Resource link is text reference only; never fetched.
    assert isinstance(res.content[8], TextContent)
    assert "https://invalid.example.test/never-fetched.pdf" in res.content[8].text
    assert "Spec document" in res.content[8].text

    # structuredContent preserved in native and NOT duplicated when content is already present.
    assert res.native == {
        "mcp": {
            "structuredContent": {"status": "ok"},
            "_meta": {"serverTag": "v2"},
        }
    }

    # 2. structuredContent-only (including empty dict {}) creates JSON text + native entry.
    empty_struct = CallToolResult(content=[], structured_content={})
    res_empty_struct = await MCPTool(FixedResultClient(empty_struct), remote).ainvoke(
        call
    )  # type: ignore[arg-type]
    assert not res_empty_struct.is_error
    assert res_empty_struct.content == [TextContent(text="{}")]
    assert res_empty_struct.native == {"mcp": {"structuredContent": {}}}

    # 3. Absent structuredContent + empty content: legal empty success.
    empty_ok = CallToolResult(content=[])
    res_empty_ok = await MCPTool(FixedResultClient(empty_ok), remote).ainvoke(call)  # type: ignore[arg-type]
    assert not res_empty_ok.is_error
    assert res_empty_ok.content == []
    assert res_empty_ok.native is None

    # 4. Remote isError=True with empty content produces readable diagnostic.
    empty_err = CallToolResult(content=[], is_error=True)
    res_empty_err = await MCPTool(FixedResultClient(empty_err), remote).ainvoke(call)  # type: ignore[arg-type]
    assert res_empty_err.is_error
    assert len(res_empty_err.content) == 1 and isinstance(
        res_empty_err.content[0], TextContent
    )

    # 5. Remote isError=True with message preserves original text and is_error.
    remote_err = CallToolResult(
        content=[MCPTextContent(type="text", text="permission denied")],
        is_error=True,
    )
    res_remote_err = await MCPTool(FixedResultClient(remote_err), remote).ainvoke(call)  # type: ignore[arg-type]
    assert res_remote_err.is_error
    assert res_remote_err.content == [TextContent(text="permission denied")]

    # 6. Unknown content block fails conversion clearly instead of silently dropping.
    unknown_block = {
        "content": [{"type": "mystery_block", "foo": "bar"}],
        "isError": False,
    }
    res_unknown = await MCPTool(FixedResultClient(unknown_block), remote).ainvoke(call)  # type: ignore[arg-type]
    assert res_unknown.is_error
    assert "Unsupported MCP content block type" in res_unknown.content[0].text  # type: ignore[union-attr]

    # 7. F3: Embedded resources preserve distinct outer block and inner resource metadata.
    layered = CallToolResult(
        content=[
            EmbeddedResource(
                type="resource",
                annotations=Annotations(audience=["assistant"]),
                meta={"layer": "outer-text"},
                resource=TextResourceContents(
                    uri="file:///docs/notes.txt",
                    mime_type="text/plain",
                    text="notes body",
                    meta={"layer": "inner-text"},
                ),
            ),
            EmbeddedResource(
                type="resource",
                annotations=Annotations(audience=["user"]),
                meta={"layer": "outer-image"},
                resource=BlobResourceContents(
                    uri="file:///img/icon.png",
                    mime_type="image/png",
                    blob=_PNG_B64,
                    meta={"layer": "inner-image"},
                ),
            ),
            EmbeddedResource(
                type="resource",
                annotations=Annotations(audience=["assistant"]),
                meta={"layer": "outer-bin"},
                resource=BlobResourceContents(
                    uri="file:///bin/archive.pdf",
                    mime_type="application/pdf",
                    blob=_PDF_B64,
                    meta={"layer": "inner-bin"},
                ),
            ),
        ]
    )
    res_layered = await MCPTool(FixedResultClient(layered), remote).ainvoke(call)  # type: ignore[arg-type]
    assert not res_layered.is_error and len(res_layered.content) == 3

    text_part = res_layered.content[0]
    assert isinstance(text_part, TextContent) and text_part.text == "notes body"
    assert text_part.native == {
        "resource": {
            "uri": "file:///docs/notes.txt",
            "mimeType": "text/plain",
            "_meta": {"layer": "inner-text"},
        },
        "annotations": {"audience": ["assistant"]},
        "_meta": {"layer": "outer-text"},
    }

    img_part = res_layered.content[1]
    assert isinstance(img_part, ImageContent) and img_part.data == _PNG_B64
    assert img_part.native == {
        "resource": {
            "uri": "file:///img/icon.png",
            "mimeType": "image/png",
            "_meta": {"layer": "inner-image"},
        },
        "annotations": {"audience": ["user"]},
        "_meta": {"layer": "outer-image"},
    }

    bin_part = res_layered.content[2]
    assert isinstance(bin_part, TextContent) and _PDF_B64 not in bin_part.text
    assert bin_part.native == {
        "resource": {
            "uri": "file:///bin/archive.pdf",
            "mimeType": "application/pdf",
            "blob": _PDF_B64,
            "_meta": {"layer": "inner-bin"},
        },
        "annotations": {"audience": ["assistant"]},
        "_meta": {"layer": "outer-bin"},
    }

    # 8. Base64 validation boundary: official mcp 2.3.0 models accept raw non-base64
    # strings, so conversion rejects malformed base64 as is_error=True without decoding.
    for invalid_b64 in ("not!!!valid***base64", "abc", "====", f"{_PNG_B64}\n"):
        for bad_block in (
            MCPImageContent(type="image", data=invalid_b64, mime_type="image/png"),
            MCPAudioContent(type="audio", data=invalid_b64, mime_type="audio/wav"),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///img/bad.png",
                    mime_type="image/png",
                    blob=invalid_b64,
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///bin/bad.bin",
                    mime_type="application/octet-stream",
                    blob=invalid_b64,
                ),
            ),
        ):
            bad_res = await MCPTool(
                FixedResultClient(CallToolResult(content=[bad_block])), remote
            ).ainvoke(call)  # type: ignore[arg-type]
            assert bad_res.is_error
            assert "base64" in bad_res.content[0].text.lower()  # type: ignore[union-attr]


@_REQUIRES_MCP
async def test_non_finite_float_overflow_and_recursive_schema_validation() -> None:
    from mcp.types import CallToolResult
    from mcp.types import TextContent as MCPTextContent
    from mcp.types import Tool as RemoteTool

    from autoagent.agent.mcp import MCPTool

    class RecordingClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any] | None]] = []

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None
        ) -> CallToolResult:
            self.calls.append((name, arguments))
            return CallToolResult(
                content=[MCPTextContent(type="text", text=json.dumps(arguments))]
            )

    # F1: JSON exponent overflow (1e400 / -1e400 / nested) must fail locally,
    # never reach Policy or remote call, while finite scientific notation & large ints work.
    client = RecordingClient()
    num_tool = MCPTool(
        client,  # type: ignore[arg-type]
        RemoteTool(
            name="num_op",
            input_schema={
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "big_int": {"type": "integer"},
                },
            },
        ),
    )
    policy_seen: list[dict[str, Any]] = []
    num_tool.policies.append(
        lambda ctx: policy_seen.append(ctx.args) or ToolDecision(action="allow")
    )

    overflow_cases = [
        '{"x": 1e400}',
        '{"x": -1e400}',
        '{"nested": {"items": [1, {"v": 1e309}]}}',
        '{"nested": [-1e500]}',
    ]
    for idx, raw_args in enumerate(overflow_cases):
        bad_call = LLMToolCall(call_id=f"ov-{idx}", name="num_op", arguments=raw_args)
        with pytest.raises(ValueError, match="Non-finite JSON number"):
            num_tool.parse_arguments(bad_call)
        with pytest.raises(ValueError, match="Non-finite JSON number"):
            await evaluate_tool_policy(num_tool, bad_call)
        err_res = await num_tool.ainvoke(bad_call)
        assert err_res.is_error
        assert err_res.call_id == bad_call.call_id
        assert err_res.name == bad_call.name
        assert "Non-finite" in err_res.content[0].text  # type: ignore[union-attr]
    assert policy_seen == []
    assert client.calls == []

    big_int = 10**100
    valid_num_call = LLMToolCall(
        call_id="num-ok",
        name="num_op",
        arguments=f'{{"x": -2.5e-4, "scale": 1e10, "big_int": {big_int}}}',
    )
    parsed_num = num_tool.parse_arguments(valid_num_call)
    assert parsed_num == {"x": -2.5e-4, "scale": 1e10, "big_int": big_int}
    assert (await evaluate_tool_policy(num_tool, valid_num_call)).action == "allow"
    assert policy_seen == [parsed_num]
    ok_num_res = await num_tool.ainvoke(valid_num_call)
    assert not ok_num_res.is_error
    assert client.calls == [("num_op", parsed_num)]

    # F2: Unguarded cyclic $ref passes check_schema but triggers RecursionError during
    # validation; parse_arguments raises distinct RuntimeError and ainvoke returns is_error=True.
    cyclic_client = RecordingClient()
    cyclic_tool = MCPTool(
        cyclic_client,  # type: ignore[arg-type]
        RemoteTool(
            name="cyclic_op",
            input_schema={
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/loop"}},
                "$defs": {"loop": {"$ref": "#/$defs/loop"}},
            },
        ),
    )
    cyclic_call = LLMToolCall(call_id="cyc-1", name="cyclic_op", arguments='{"x": 1}')
    with pytest.raises(
        RuntimeError, match="Cannot validate tool arguments against schema"
    ) as exc_info:
        cyclic_tool.parse_arguments(cyclic_call)
    assert isinstance(exc_info.value.__cause__, RecursionError)

    cyclic_res = await cyclic_tool.ainvoke(cyclic_call)
    assert cyclic_res.is_error
    assert cyclic_res.call_id == "cyc-1"
    assert cyclic_res.name == "cyclic_op"
    assert "Cannot validate tool arguments against schema" in cyclic_res.content[0].text  # type: ignore[union-attr]
    assert cyclic_client.calls == []

    # F2: Legitimate recursive $ref schema (tree node) continues to work normally.
    tree_client = RecordingClient()
    tree_tool = MCPTool(
        tree_client,  # type: ignore[arg-type]
        RemoteTool(
            name="tree_op",
            input_schema={
                "type": "object",
                "$defs": {
                    "node": {
                        "type": "object",
                        "properties": {
                            "val": {"type": "integer"},
                            "child": {"$ref": "#/$defs/node"},
                        },
                        "required": ["val"],
                    }
                },
                "properties": {"root": {"$ref": "#/$defs/node"}},
                "required": ["root"],
            },
        ),
    )
    tree_ok_call = LLMToolCall(
        call_id="tree-ok",
        name="tree_op",
        arguments='{"root": {"val": 1, "child": {"val": 2, "child": {"val": 3}}}}',
    )
    expected_tree = {"root": {"val": 1, "child": {"val": 2, "child": {"val": 3}}}}
    assert tree_tool.parse_arguments(tree_ok_call) == expected_tree
    tree_ok_res = await tree_tool.ainvoke(tree_ok_call)
    assert not tree_ok_res.is_error
    assert tree_client.calls == [("tree_op", expected_tree)]

    tree_bad_call = LLMToolCall(
        call_id="tree-bad",
        name="tree_op",
        arguments='{"root": {"val": 1, "child": {"val": "not-an-int"}}}',
    )
    with pytest.raises(ValueError, match="Invalid tool arguments"):
        tree_tool.parse_arguments(tree_bad_call)
    tree_bad_res = await tree_tool.ainvoke(tree_bad_call)
    assert tree_bad_res.is_error
    assert len(tree_client.calls) == 1
