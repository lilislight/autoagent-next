"""Run the existing Event workloads against both User Event record layouts."""

import runpy
from operator import attrgetter
from pathlib import Path
from typing import Any

from autoagent.core import UserEvent


def main() -> None:
    workload = (
        Path(__file__).resolve().parents[1] / "phase4.3-user-event/run_user_events.py"
    )
    benchmark = runpy.run_path(str(workload))
    event_type = attrgetter("type" if hasattr(UserEvent, "type") else "kind")

    def count_user_event(sink: Any, event: UserEvent) -> None:
        # The workload's mapper uses the phase as its authored message type.
        sink.user_counts[event_type(event)] += 1

    benchmark["Sink"].append_user_event = count_user_event
    benchmark["main"]()


if __name__ == "__main__":
    main()
