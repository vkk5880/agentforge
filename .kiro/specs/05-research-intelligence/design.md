# Design: Research Intelligence

Milestone: M3.

## Approach

- `/backend/research_engine/`: researcher, sanitizer, verifier, splitter and submasters, split loop, challenger loop, integrator.
- Every agent role runs fresh via `/backend/agent_runtime/`; notes written only with ACL grants.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
