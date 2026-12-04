# Requirements: Integration, Guardian and Quality

Milestone: M4/M5. 5-level QA with protected baseline, Mission Guardian 2.0, Agent Passport, replay, MCP server, Mission Control UI and demo.

## EARS requirements

1. WHEN a task completes, THE SYSTEM SHALL verify it through five levels: Point, Group Handler, Module, Protected Baseline in `/tests/baseline/`, and Final Mission Verifier.
2. IF a worker changes `/tests/baseline/` without an approved `TEST_CHANGE` issue, THE SYSTEM SHALL reject the change.
3. WHEN the Guardian detects drift or a stall, THE SYSTEM SHALL open an issue and publish an SSE event, and SHALL NOT modify charter, notes, plans or code.
4. WHEN an agent action occurs, THE SYSTEM SHALL record an Agent Passport entry with Decimal cost and no secrets.
5. WHEN a recorded mission is replayed, THE SYSTEM SHALL reproduce the same outputs deterministically.
6. WHEN the MCP server or UI performs an action, THE SYSTEM SHALL route it through backend policy gates.
7. WHEN the demo fixtures run, THE SYSTEM SHALL complete the demo mission in under 3 minutes.

## Correctness properties

- Guardian purity: Guardian code paths have no write access to charter, notes, plans or code.
- Baseline protection: baseline files are unchanged after any worker run.
- Cost exactness: totals use `Decimal` and equal the sum of entries.
- Replay determinism: same recording yields identical results.
- Secret hygiene: passports, logs and UI responses contain no environment values.
