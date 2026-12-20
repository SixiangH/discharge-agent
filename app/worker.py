"""python -m app.worker --database app/data/discharge_agent.db [--once]."""
import argparse
import time
from app.services.workflow_runtime import WorkflowRuntime


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="app/data/discharge_agent.db")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    runtime = WorkflowRuntime(args.database)
    while True:
        result = runtime.work_once()
        if args.once:
            print(result["status"] if result else "idle")
            return
        if result is None:
            time.sleep(.5)


if __name__ == "__main__":
    main()
