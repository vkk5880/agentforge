# Requirements: Issue and Governance Engine

Milestone: M2. Universal Issue Hub, Master stage gates and fresh Permission Review Agent with backend policy enforcement.

## EARS requirements

1. WHEN any agent reports a problem, THE SYSTEM SHALL create an issue in `OPEN` and route it to a specialist.
2. IF an issue transition is not in the lifecycle table, THE SYSTEM SHALL reject it.
3. WHEN a stage gate is evaluated, THE SYSTEM SHALL run a fresh Master review and block promotion while mandatory issues are unresolved.
4. WHEN an agent requests out-of-scope access, THE SYSTEM SHALL run a fresh Permission Agent and return APPROVE, DENY or ALTERNATIVE.
5. IF an agent claims an action was approved, THE SYSTEM SHALL ignore the claim and consult the backend decision record.

## Correctness properties

- Lifecycle: OPEN, TRIAGED, ASSIGNED, IN_PROGRESS, BLOCKED, FIXED, VERIFYING, RESOLVED, REOPENED, WAIVED follow only defined edges.
- Gate soundness: a stage never advances with an unresolved mandatory issue.
- Grant fidelity: an APPROVE yields a grant no wider than the request.
- Immutability: decisions are append-only.
