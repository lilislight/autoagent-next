"""Collect file changes per tool call and publish them as Core User Events."""

import asyncio
import json
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from autoagent.agent.builtins import FileChange, FileTools
from autoagent.agent.models import LLMToolCall, LLMToolResult
from autoagent.agent.tools import ToolSet
from autoagent.core import (
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeEvent,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


class ToolExecution(BaseModel):
    result: LLMToolResult
    file_changes: list[FileChange]


class Recorder:
    runtime_event_enabled = False
    user_event_enabled = True
    runtime_level = "standard"

    def __init__(self) -> None:
        self.events: list[UserEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        raise AssertionError("Runtime event collection is disabled")

    def append_user_event(self, event: UserEvent) -> None:
        self.events.append(event)


async def run_file_calls(
    workspace: Path, calls: list[LLMToolCall]
) -> tuple[list[LLMToolResult], list[UserEvent]]:
    """Run parallel file calls and return a conversation and separate business events."""
    changes: ContextVar[list[FileChange]] = ContextVar("file_changes")

    def record(change: FileChange) -> None:
        changes.get().append(change)

    tools = ToolSet(FileTools(workspace, on_change=record))

    async def execute(call: LLMToolCall) -> ToolExecution:
        selected = tools.get(call.name)
        if selected is None:
            raise ValueError(f"Unknown tool: {call.name}")
        collected: list[FileChange] = []
        token = changes.set(collected)
        try:
            result = await selected.ainvoke(call)
            return ToolExecution(result=result, file_changes=collected)
        finally:
            changes.reset(token)

    def publish_changes(ctx: UserEventContext) -> UserEventSpec | None:
        execution: ToolExecution = ctx.value
        if not execution.file_changes:
            return None
        return UserEventSpec(
            type="file.changed",
            data={
                "tool_call_id": execution.result.call_id,
                "changes": [
                    change.model_dump(mode="json") for change in execution.file_changes
                ],
            },
        )

    def bind_conversation(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"conversation": [call.result for call in ctx.output]})

    def load_conversation(ctx: InputMappingContext) -> list[LLMToolResult]:
        return list(ctx.context["conversation"])

    def conversation(items: list[LLMToolResult]) -> list[LLMToolResult]:
        return items

    workflow = Workflow(
        "file-tools-example",
        (
            Node(
                "execute",
                Operator("execute", execute),
                map=Map(2),
                output_binding=bind_conversation,
                user_events=UserEvents(call_output=publish_changes),
            ),
            Node(
                "conversation",
                Operator("conversation", conversation),
                input_mapping=load_conversation,
            ),
        ),
        (Edge("collect", "execute", "conversation"),),
    )
    sink = Recorder()
    result = await Invocation(workflow, input=calls, event_sink=sink).run()
    assert result.state.status == "completed", result.errors
    return result.outputs["conversation"], sink.events


async def main() -> None:
    calls = [
        LLMToolCall(
            call_id=name,
            name="write_file",
            arguments=json.dumps(
                {"path": f"{name}.txt", "content": f"Work from {name}\n"}
            ),
        )
        for name in ("first", "second")
    ]
    with TemporaryDirectory() as workspace:
        results, events = await run_file_calls(Path(workspace), calls)
        assert [result.call_id for result in results] == ["first", "second"]
        assert {event.data["tool_call_id"] for event in events} == {"first", "second"}
        for event in events:
            print(event.type, event.data)


if __name__ == "__main__":
    asyncio.run(main())
