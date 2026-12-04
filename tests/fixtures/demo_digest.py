"""Rewrite the expected trace digest of the recorded demo fixture after editing its steps.

Run with: python -m tests.fixtures.demo_digest
"""

import json
from pathlib import Path

from backend.monitoring.replay_engine import RecordedRunFixture, compute_trace_digest

DEMO_PATH = Path(__file__).with_name("demo_missions.json")


def main() -> None:
    document = json.loads(DEMO_PATH.read_text(encoding="utf-8"))
    for entry in document["fixtures"]:
        entry["expected_trace_digest"] = compute_trace_digest(
            RecordedRunFixture.model_validate(entry)
        )
    DEMO_PATH.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
