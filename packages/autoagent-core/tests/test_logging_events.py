"""Standard logging integration for both event categories."""

import logging
from functools import partial

import pytest

from autoagent.core import (
    Invocation,
    Node,
    Operator,
    RuntimeEventLevel,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    log_runtime_event,
    log_user_event,
)


@pytest.fixture
def workflow() -> Workflow:
    def work(value: int) -> None:
        return None

    return Workflow("log-events", (Node("exit", Operator("work", work)),), ())


@pytest.mark.parametrize("level", ["basic", "standard", "full"])
async def test_logging_functions_writes_selected_events(
    level: RuntimeEventLevel,
    workflow: Workflow,
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("test.autoagent.workflow")
    with caplog.at_level(logging.INFO, logger=logger.name):
        on_runtime = partial(
            log_runtime_event, logger=logger, log_level=logging.WARNING
        )
        result = await Invocation(
            workflow,
            invocation_id="example",
            input=7,
            context={"labels": ["ready"]},
            runtime_event_handler=on_runtime,
            runtime_event_level=level,
        ).run()

    assert result.outputs == {"exit": None}
    records = [record for record in caplog.records if record.name == logger.name]
    assert all(record.levelno == logging.WARNING for record in records)
    events = [record.runtime_event for record in records]
    assert len(events) == (5 if level == "basic" else 7)
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))
    assert all(event.invocation_id == "example" for event in events)
    assert events[-1].event_type == "InvocationCompleted"
    message = records[-1].getMessage()
    assert "InvocationCompleted invocation_id=example" in message
    assert f"timestamp_us={events[-1].timestamp}" in message

    if level == "full":
        assert "'labels': ['ready']" in records[0].getMessage()
        [completed] = [
            record
            for record in records
            if record.runtime_event.event_type == "NodeCompleted"
        ]
        assert completed.getMessage().endswith(" data=None")
        assert message.endswith(" data={'exit': None}")
    else:
        assert all(not event.has_data for event in events)
        assert all(" data=" not in record.getMessage() for record in records)


async def test_logging_functions_is_opt_in_and_respects_logger_level(
    workflow: Workflow, caplog: pytest.LogCaptureFixture
) -> None:
    name = "autoagent.core.events.runtime"
    with caplog.at_level(logging.INFO, logger=name):
        await Invocation(workflow, input=7).run()
        await Invocation(
            workflow,
            input=7,
            runtime_event_handler=partial(log_runtime_event, log_level=logging.DEBUG),
            runtime_event_level="full",
        ).run()
        assert not [record for record in caplog.records if record.name == name]

        await Invocation(
            workflow,
            input=7,
            runtime_event_handler=log_runtime_event,
            runtime_event_level="basic",
        ).run()
    records = [record for record in caplog.records if record.name == name]
    assert len(records) == 5
    assert all(record.levelno == logging.INFO for record in records)
    assert records[0].runtime_event.event_type == "InvocationCreated"


async def test_logging_handler_failure_uses_existing_event_isolation(
    workflow: Workflow, caplog: pytest.LogCaptureFixture
) -> None:
    delivered = []

    class FailFirst(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            event = record.runtime_event
            if event.sequence == 1:
                raise RuntimeError("first log write failed")
            delivered.append(event.sequence)

    logger = logging.getLogger("test.autoagent.failing_handler")
    handler = FailFirst()
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            result = await Invocation(
                workflow,
                input=7,
                runtime_event_handler=partial(log_runtime_event, logger=logger),
                runtime_event_level="basic",
            ).run()
    finally:
        logger.removeHandler(handler)

    assert result.outputs == {"exit": None} and not result.errors
    assert delivered == [2, 3, 4, 5]
    assert "first log write failed" in caplog.text


@pytest.mark.parametrize("runtime_on", [False, True])
async def test_logging_user_event_has_structured_message(
    runtime_on: bool, caplog: pytest.LogCaptureFixture
) -> None:
    from dataclasses import replace

    def double(value: int) -> int:
        return value * 2

    contexts: list[UserEventContext] = []

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        contexts.append(ctx)
        return UserEventSpec("result.ready", {"result": [ctx.value]})

    node = Node(
        "exit",
        Operator("double", double),
        user_events=UserEvents(call_output=mapper),
    )
    workflow = Workflow("log-messages", (node,), ())
    logger = logging.getLogger("test.autoagent.messages")
    on_runtime = (
        partial(log_runtime_event, logger=logger, log_level=logging.WARNING)
        if runtime_on
        else None
    )
    on_user = partial(log_user_event, logger=logger, log_level=logging.WARNING)
    with caplog.at_level(logging.ERROR, logger=logger.name):
        await Invocation(
            workflow,
            input=2,
            runtime_event_handler=on_runtime,
            user_event_handler=on_user,
            runtime_event_level="basic",
        ).run()
    assert not [record for record in caplog.records if record.name == logger.name]

    with caplog.at_level(logging.INFO, logger=logger.name):
        result = await Invocation(
            workflow,
            input=3,
            invocation_id="with-events",
            runtime_event_handler=on_runtime,
            user_event_handler=on_user,
            runtime_event_level="basic",
        ).run()
        await Invocation(
            replace(workflow, id="runtime-only"),
            input=4,
            invocation_id="without-user-events",
            runtime_event_handler=on_runtime,
            runtime_event_level="basic",
        ).run()

    assert result.outputs == {"exit": 6}
    records = [record for record in caplog.records if record.name == logger.name]
    [user] = [record for record in records if hasattr(record, "user_event")]
    runtime = [record for record in records if hasattr(record, "runtime_event")]
    assert len(runtime) == (10 if runtime_on else 0)
    assert all(record.levelno == logging.WARNING for record in records)
    event = user.user_event
    assert (event.invocation_id, event.sequence, event.type, event.data) == (
        "with-events",
        1,
        "result.ready",
        {"result": [6]},
    )
    [ctx] = [ctx for ctx in contexts if ctx.invocation_id == "with-events"]
    assert (ctx.node_id, ctx.phase, ctx.attempt, ctx.unit_index) == (
        "exit",
        "call_output",
        1,
        0,
    )
    message = user.getMessage()
    assert message == (
        f"UserEvent invocation_id=with-events sequence=1 timestamp_us={event.timestamp} "
        "type=result.ready data={'result': [6]}"
    )
