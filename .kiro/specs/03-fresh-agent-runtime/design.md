# Design: Fresh Agent Runtime

Milestone: M1.

## Approach

- `ContextFirewall` builds the packet from ACL-approved notes. `FreshAgentLauncher` fixes the four isolation flags and has no override path.
- `OutputValidator` parses output with strict Pydantic v2 models and returns typed result or a validation error.
- Canary proof lives in `/tests/integration/` and is re-run by the quality gate hook.
- A static check in `/scripts/verify_m1.py` scans for spawn calls outside the runtime package.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
