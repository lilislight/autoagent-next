"""Bind independent callbacks from test event collectors."""

from typing import Any


def handlers(collector: Any) -> dict[str, Any]:
    if collector is None:
        return {}
    options = {}
    if collector.collect_runtime:
        options["runtime_event_handler"] = collector.record_runtime
        options["runtime_event_level"] = collector.runtime_level
    if collector.collect_user:
        options["user_event_handler"] = collector.record_user
    return options
