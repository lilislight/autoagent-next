"""Run the existing workloads with the authored User Event type."""

import runpy
from pathlib import Path


def main() -> None:
    workload = (
        Path(__file__).resolve().parents[1] / "phase4.3-user-event/run_user_events.py"
    )
    benchmark = runpy.run_path(str(workload))
    benchmark["main"]()


if __name__ == "__main__":
    main()
