# Design: Knowledge and Access Hub

Milestone: M2.

## Approach

- `/backend/knowledge_hub/`: seven zones (Charter, Research Library, Summary Notes, Shared Watchlist, Cross-Agent Requests, Logs, Access Control and Decisions) behind one repository interface.
- ACL engine resolves the requester's grants by scope path, checks action, expiry and revocation, then returns allow or deny with reason.
- Request claim uses a single conditional update to guarantee atomicity.
- Prompt text is never an input to ACL decisions.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
