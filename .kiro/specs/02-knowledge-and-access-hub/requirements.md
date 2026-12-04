# Requirements: Knowledge and Access Hub

Milestone: M2. 7-zone Central Knowledge Hub, shared watchlist, cross-agent requests and hierarchical capability ACL.

## EARS requirements

1. WHEN an agent reads or writes a note, THE SYSTEM SHALL validate a scoped capability grant in the backend before the operation.
2. IF no matching grant exists, THE SYSTEM SHALL deny the operation and write an audit entry.
3. WHEN a grant is issued on a parent scope, THE SYSTEM SHALL apply it to child scopes only, never to siblings or ancestors.
4. WHEN two agents claim the same cross-agent research request, THE SYSTEM SHALL assign it to exactly one.
5. WHEN a grant expires or is revoked, THE SYSTEM SHALL deny subsequent use immediately.

## Correctness properties

- Deny by default: no grant implies no access.
- Hierarchy monotonicity: a grant never widens beyond its scope subtree.
- Atomic claim: a request has at most one claimant.
- Auditability: every allow and deny has an audit record.
