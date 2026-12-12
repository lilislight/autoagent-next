"""Exercise actual Core file-change events, including parallel call isolation."""

import json
import runpy
from dataclasses import fields
from pathlib import Path

from autoagent.agent.models import LLMToolCall
from autoagent.core import UserEvent


async def test_parallel_file_calls_publish_only_their_own_committed_changes(
    tmp_path: Path,
) -> None:
    example = (
        Path(__file__).resolve().parents[1]
        / "packages/autoagent-agent/examples/file_tools_core_workflow.py"
    )
    run_file_calls = runpy.run_path(str(example))["run_file_calls"]
    calls = [
        LLMToolCall(
            call_id=name,
            name="write_file",
            arguments=json.dumps({"path": f"{name}.txt", "content": name}),
        )
        for name in ("left", "right")
    ]
    results, events = await run_file_calls(tmp_path, calls)
    assert [item.call_id for item in results] == ["left", "right"]
    assert all(
        not result.is_error and not hasattr(result, "file_changes")
        for result in results
    )
    assert len(events) == 2
    assert {event.sequence for event in events} == {1, 2}
    for event in events:
        assert isinstance(event, UserEvent)
        assert [field.name for field in fields(event)] == [
            "invocation_id",
            "sequence",
            "timestamp",
            "type",
            "data",
        ]
        assert event.type == "file.changed"
        [change] = event.data["changes"]
        name = event.data["tool_call_id"]
        assert change["path"] == str(tmp_path / f"{name}.txt")
        assert change["operation"] == "create"
        assert (tmp_path / f"{name}.txt").read_text(encoding="utf-8") == name
