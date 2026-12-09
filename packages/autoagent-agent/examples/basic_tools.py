"""Basic Tool examples: plain functions, @tool metadata, bound methods, sync/async, Pydantic."""

from __future__ import annotations

import asyncio
import threading
from typing import Annotated

from pydantic import BaseModel, Field

from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import FunctionTool, ToolSet, tool


class FilterSpec(BaseModel):
    tag: str
    min_score: float = 0.0


def add(a: int, b: int = 1) -> int:
    """Add two integers."""
    return a + b


@tool(
    name="search_notes",
    description="Search notes with a structured filter.",
    strict=True,
)
async def search(
    query: Annotated[str, Field(description="Search query text.")],
    filter_spec: FilterSpec,
    limit: int = 5,
) -> dict[str, object]:
    await asyncio.sleep(0)
    return {
        "query": query,
        "tag": filter_spec.tag,
        "min_score": filter_spec.min_score,
        "limit": limit,
    }


class InventoryService:
    """Ordinary Python object holding state; bound methods become tools directly."""

    def __init__(self, stock: dict[str, int]) -> None:
        self._stock = dict(stock)

    def check_stock(self, sku: str) -> dict[str, object]:
        """Look up stock count on the caller's thread."""
        return {
            "sku": sku,
            "quantity": self._stock.get(sku, 0),
            "thread_id": threading.get_ident(),
        }


async def main() -> None:
    caller_thread = threading.get_ident()
    inventory = InventoryService({"book-1": 12})

    # Plain function, @tool-decorated async function, and bound method in ToolSet.
    tools = ToolSet([add, search, inventory.check_stock])
    print("Registered tools:", [d.name for d in tools.definitions])

    # 1. Plain function keeps normal Python callability AND works via Tool.ainvoke.
    assert add(2, 3) == 5
    add_res = await tools["add"].ainvoke(
        LLMToolCall(call_id="c1", name="add", arguments='{"a": "10"}')
    )
    assert not add_res.is_error and add_res.content[0].text == "11"
    print("[add]", add_res.content[0].text)

    # 2. @tool preserves normal async callability while supplying metadata to Tool.
    direct = await search("agents", FilterSpec(tag="design"))
    assert direct["limit"] == 5
    search_tool = tools["search_notes"]
    assert search_tool.definition.strict is True
    assert (
        search_tool.definition.description == "Search notes with a structured filter."
    )
    search_res = await search_tool.ainvoke(
        LLMToolCall(
            call_id="c2",
            name="search_notes",
            arguments='{"query": "tools", "filter_spec": {"tag": "phase3", "min_score": 0.8}, "limit": "3"}',
        )
    )
    assert not search_res.is_error
    print("[search_notes]", search_res.content[0].text)

    # 3. Bound method runs synchronously on the current thread with instance state.
    stock_res = await tools["check_stock"].ainvoke(
        LLMToolCall(call_id="c3", name="check_stock", arguments='{"sku": "book-1"}')
    )
    assert not stock_res.is_error
    assert str(caller_thread) in stock_res.content[0].text
    print("[check_stock]", stock_res.content[0].text)

    # 4. Explicit FunctionTool can override decorator metadata per instance.
    aliased = FunctionTool(
        search, name="search_v2", description="Overridden description."
    )
    assert aliased.definition.name == "search_v2"
    assert aliased.definition.description == "Overridden description."
    print("[override]", aliased.definition.name, "->", aliased.definition.description)


if __name__ == "__main__":
    asyncio.run(main())
