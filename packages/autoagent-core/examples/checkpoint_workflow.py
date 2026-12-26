"""Park an invocation, persist its native checkpoint externally, and respond."""

import asyncio
import pickle
from pathlib import Path
from tempfile import TemporaryDirectory

from autoagent.core import Invocation, Node, Operator, RuntimeAPI, Suspension, Workflow


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request="How much should we add?", output=value)


def add(value: int, response: int) -> int:
    return value + response


async def main() -> None:
    workflow = Workflow(
        "checkpoint-example",
        (Node("exit", Operator("ask", ask, continuations={"add": add})),),
        (),
        version="1",
    )
    invocation = Invocation(workflow, input=40)
    parked = await invocation.run()
    [request_id] = parked.state.suspensions
    with TemporaryDirectory() as directory:
        path = Path(directory) / "parked.pkl"
        path.write_bytes(pickle.dumps(invocation.checkpoint()))
        invocation.unload()

        restored = Invocation.from_checkpoint(workflow, pickle.loads(path.read_bytes()))
        result = await restored.resume({request_id: 2})
        print(result.outputs["exit"])


if __name__ == "__main__":
    asyncio.run(main())
