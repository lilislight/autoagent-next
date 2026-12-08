"""Standard logging integration for Runtime Events."""

import logging

import pytest

from autoagent.core import (
    Invocation,
    LoggingRuntimeEventSink,
    Node,
    Operator,
    RuntimeEventLevel,
    Workflow,
)


@pytest.fixture
def workflow() -> Workflow:
    def work(value: int) -> None:
        return None

    return Workflow("log-events", (Node("exit", Operator("work", work)),), ())


@pytest.mark.parametrize("level", ["basic", "standard", "full"])
async def test_logging_sink_writes_selected_events(
    level: RuntimeEventLevel,
    workflow: Workflow,
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("test.autoagent.workflow")
    with caplog.at_level(logging.INFO, logger=logger.name):
        sink = LoggingRuntimeEventSink(
            level=level, logger=logger, log_level=logging.WARNING
        )
        result = await Invocation(
            workflow,
            invocation_id="example",
            input=7,
            context={"labels": ["ready"]},
            event_sink=sink,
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


async def test_logging_sink_is_opt_in_and_respects_logger_level(
    workflow: Workflow, caplog: pytest.LogCaptureFixture
) -> None:
    name = "autoagent.core.events.runtime"
    with caplog.at_level(logging.INFO, logger=name):
        await Invocation(workflow, input=7).run()
        await Invocation(
            workflow,
            input=7,
            event_sink=LoggingRuntimeEventSink(level="full", log_level=logging.DEBUG),
        ).run()
        assert not [record for record in caplog.records if record.name == name]

        await Invocation(workflow, input=7, event_sink=LoggingRuntimeEventSink()).run()
    records = [record for record in caplog.records if record.name == name]
    assert len(records) == 5
    assert all(record.levelno == logging.INFO for record in records)
    assert records[0].runtime_event.event_type == "InvocationCreated"


async def test_logging_handler_failure_uses_existing_sink_isolation(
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
                workflow, input=7, event_sink=LoggingRuntimeEventSink(logger=logger)
            ).run()
    finally:
        logger.removeHandler(handler)

    assert result.outputs == {"exit": None} and not result.errors
    assert delivered == [2, 3, 4, 5]
    assert "first log write failed" in caplog.text
