# Requirements: Fresh Agent Runtime

Milestone: M1. Disposable Kiro Crew sessions with ContextFirewall, OutputValidator, FreshAgentLauncher and a canary isolation proof.

## EARS requirements

1. WHEN any module needs an agent run, THE SYSTEM SHALL invoke it through `FreshAgentLauncher` in `/backend/agent_runtime/` with `include_memory=False`, `include_lessons=False`, `include_project=False`, `keep=False`.
2. WHEN a task packet is built, THE SYSTEM SHALL include only authorized notes, charter constraints and the output schema.
3. IF an agent output fails schema validation, THE SYSTEM SHALL reject it and not persist it.
4. IF a session would reuse a previous session, THE SYSTEM SHALL refuse the launch.
5. WHEN the canary agent is launched twice, THE SYSTEM SHALL show the second run has no knowledge of the first run's secret.

## Correctness properties

- Isolation: no run observes another run's context.
- Minimal packet: packet content is a subset of authorized inputs.
- Validated-only persistence: only schema-valid outputs reach storage.
- Single spawn point: no spawn call exists outside `/backend/agent_runtime/`.
