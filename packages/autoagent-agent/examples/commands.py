"""Standalone CommandTools example using direct argv, shell commands, and process management."""

import asyncio
import json
import os
import shutil
import sys
from tempfile import TemporaryDirectory
from typing import Any

from autoagent.agent.builtins import CommandTools
from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import ToolSet


async def invoke(tool: Any, **args: Any) -> dict[str, Any]:
    result = await tool.ainvoke(
        LLMToolCall(
            call_id="demo",
            name=tool.definition.name,
            arguments=json.dumps(args),
        )
    )
    if result.is_error:
        raise RuntimeError(result.content[0].text)
    return json.loads(result.content[0].text)


async def main() -> None:
    with TemporaryDirectory() as workspace:
        async with CommandTools(workspace) as commands:
            tools = ToolSet(commands)
            print("tools:", [definition.name for definition in tools.definitions])

            # 1. Direct argv execution with yield_seconds=0 and incremental reads.
            started = await invoke(
                commands.execute_command,
                command=[
                    sys.executable,
                    "-u",
                    "-c",
                    "import time; print('start'); time.sleep(0.15); print('done')",
                ],
                yield_seconds=0,
            )
            process_id = started["process_id"]
            print("started:", started["state"], started["output"], end="")
            result = started
            while result["state"] == "running" or result["has_more"]:
                result = await invoke(
                    commands.manage_process,
                    operation="wait",
                    process_id=process_id,
                    cursor=result["next_cursor"],
                    wait_seconds=1,
                )
                print(result["output"], end="")

            # 2. Non-consuming reread from cursor=0 after exit.
            reread = await invoke(
                commands.manage_process,
                operation="read",
                process_id=process_id,
                cursor=0,
            )
            print("reread:", repr(reread["output"]))

            # 3. Shell command string when a default shell is available.
            if (os.name == "posix" and shutil.which("bash")) or (
                os.name == "nt" and (shutil.which("pwsh") or shutil.which("powershell"))
            ):
                shell_res = await invoke(
                    commands.execute_command,
                    command="echo shell-ok",
                )
                print("shell:", shell_res["state"], repr(shell_res["output"]))

            # 4. Explicit terminate on a long-running process and list retained records.
            long_proc = await invoke(
                commands.execute_command,
                command=[sys.executable, "-c", "import time; time.sleep(30)"],
                yield_seconds=0,
            )
            stopped = await invoke(
                commands.manage_process,
                operation="terminate",
                process_id=long_proc["process_id"],
            )
            print("terminated:", stopped["state"])
            summary = await invoke(commands.manage_process, operation="list")
            print("retained_count:", len(summary["processes"]))


if __name__ == "__main__":
    asyncio.run(main())
