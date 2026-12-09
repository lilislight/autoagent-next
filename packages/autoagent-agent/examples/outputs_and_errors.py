"""Tool output conversion and unified model-facing error handling examples."""

from __future__ import annotations

import asyncio

from autoagent.agent.models import (
    DataSource,
    ImageContent,
    LLMContent,
    LLMToolCall,
    TextContent,
)
from autoagent.agent.tools import FunctionTool


async def main() -> None:
    handler_invoked = False

    def echo_text(msg: str) -> str:
        nonlocal handler_invoked
        handler_invoked = True
        return msg

    def return_structured() -> dict[str, object]:
        return {"ok": True, "items": [1, 2]}

    def return_empty_list() -> list[str]:
        return []

    def return_none() -> None:
        return None

    def return_multimodal() -> list[LLMContent]:
        return [
            TextContent(text="Chart rendered."),
            ImageContent(
                source=DataSource(data="iVBORw0KGgo=", mime_type="image/png"),
                detail="low",
            ),
        ]

    def fail_runtime(code: int) -> str:
        raise RuntimeError(f"upstream unavailable ({code})")

    def return_unconvertible() -> object:
        return object()

    # 1. Plain string (even one starting with "Error:") stays is_error=False.
    echo_tool = FunctionTool(echo_text)
    res_str = await echo_tool.ainvoke(
        LLMToolCall(
            call_id="c1",
            name="echo_text",
            arguments='{"msg": "Error: this is normal text output"}',
        )
    )
    assert not res_str.is_error
    assert res_str.content == (TextContent(text="Error: this is normal text output"),)
    print("[str]", res_str.is_error, res_str.content[0].text)

    # 2. Dict, empty list, None -> JSON text in single TextContent.
    res_dict = await FunctionTool(return_structured).ainvoke(
        LLMToolCall(call_id="c2", name="return_structured", arguments="{}")
    )
    res_empty = await FunctionTool(return_empty_list).ainvoke(
        LLMToolCall(call_id="c3", name="return_empty_list", arguments="{}")
    )
    res_none = await FunctionTool(return_none).ainvoke(
        LLMToolCall(call_id="c4", name="return_none", arguments="{}")
    )
    assert res_dict.content[0].text == '{"ok": true, "items": [1, 2]}'
    assert res_empty.content[0].text == "[]"
    assert res_none.content[0].text == "null"
    print(
        "[json]",
        res_dict.content[0].text,
        res_empty.content[0].text,
        res_none.content[0].text,
    )

    # 3. Sequence of LLMContent preserves text + image blocks untouched.
    res_mm = await FunctionTool(return_multimodal).ainvoke(
        LLMToolCall(call_id="c5", name="return_multimodal", arguments="{}")
    )
    assert not res_mm.is_error and len(res_mm.content) == 2
    assert isinstance(res_mm.content[0], TextContent)
    assert isinstance(res_mm.content[1], ImageContent)
    print("[multimodal]", [part.type for part in res_mm.content])

    # 4. Invalid arguments -> is_error=True without invoking handler.
    handler_invoked = False
    res_invalid = await echo_tool.ainvoke(
        LLMToolCall(call_id="c6", name="echo_text", arguments='{"wrong": 1}')
    )
    assert res_invalid.is_error and not handler_invoked
    print("[invalid-args]", res_invalid.content[0].text)

    # 5. Ordinary handler exception -> is_error=True readable text without traceback.
    res_err = await FunctionTool(fail_runtime).ainvoke(
        LLMToolCall(call_id="c7", name="fail_runtime", arguments='{"code": 503}')
    )
    assert res_err.is_error
    assert "RuntimeError" in res_err.content[0].text
    assert "Traceback" not in res_err.content[0].text
    print("[handler-error]", res_err.content[0].text)

    # 6. Unconvertible return value -> is_error=True readable text.
    res_bad = await FunctionTool(return_unconvertible).ainvoke(
        LLMToolCall(call_id="c8", name="return_unconvertible", arguments="{}")
    )
    assert res_bad.is_error
    print("[unconvertible]", res_bad.content[0].text)


if __name__ == "__main__":
    asyncio.run(main())
