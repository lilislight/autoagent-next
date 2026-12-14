"""Use FileTools directly and collect changes independently of LLM output."""

import asyncio
import json
from queue import SimpleQueue
from tempfile import TemporaryDirectory

from autoagent.agent.builtins import FileChange, FileTools
from autoagent.agent.models import LLMToolCall


async def main() -> None:
    changes: SimpleQueue[FileChange] = SimpleQueue()
    with TemporaryDirectory() as workspace:
        files = FileTools(workspace, on_change=changes.put)
        for selected, name, arguments in (
            (
                files.write_file,
                "write_file",
                {"path": "note.txt", "content": "hello\n"},
            ),
            (
                files.edit_file,
                "edit_file",
                {
                    "path": "note.txt",
                    "edits": [{"old_text": "hello", "new_text": "world"}],
                },
            ),
            (files.read_file, "read_file", {"path": "note.txt"}),
        ):
            result = await selected.ainvoke(
                LLMToolCall(call_id=name, name=name, arguments=json.dumps(arguments))
            )
            print(result.model_dump_json())
        while not changes.empty():
            print(changes.get_nowait().model_dump_json())


if __name__ == "__main__":
    asyncio.run(main())
