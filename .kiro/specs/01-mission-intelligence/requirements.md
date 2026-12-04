# Requirements: Mission Intelligence

Milestone: M1. Stateless MissionController, Master Clarifier and immutable Mission Charter with a persisted state machine.

## EARS requirements

1. WHEN a user submits a natural-language mission, THE SYSTEM SHALL create a mission record and start a fresh Clarifier run.
2. WHEN the Clarifier returns validated answers, THE SYSTEM SHALL produce an immutable Mission Charter stored in the Charter zone.
3. IF a state transition is not in the allowed transition table, THE SYSTEM SHALL reject it and leave the mission state unchanged.
4. WHEN the controller process restarts, THE SYSTEM SHALL resume every mission from persisted database state alone.
5. IF a charter modification is attempted after lock, THE SYSTEM SHALL reject it and record an audit entry.

## Correctness properties

- Statelessness: two controller instances over the same database give identical results.
- Charter immutability: a locked charter's content hash never changes.
- Transition safety: only edges in the transition table are reachable.
