# Requirements: Agent Network and Settings

Milestone: live Kiro Crew integration. A live graph of agent runs and hub activity, plus graph-driven settings for roles, models and hub access. All data comes from existing tables.

## EARS requirements

1. WHEN a client requests `GET /api/v1/missions/{id}/graph`, THE SYSTEM SHALL return nodes (mission, runs, `knowledge_hub`, `issue_hub`) and edges (`spawned_by`, `hub_read`, `hub_write`, `permission_request`, `guardian_issue`) derived only from stored rows, with `version` and `generated_at`.
2. WHEN a run has a passport, THE SYSTEM SHALL show its cost as a Decimal string on the run node.
3. WHEN a client requests `GET /api/v1/missions/{id}/tasks/graph`, THE SYSTEM SHALL return the latest task DAG as nodes with status and wave plus dependency edges.
4. WHEN a graph-relevant row is written (hub access, permission decision or resolution, Guardian issue, passport, run audit, settings or grant change), THE SYSTEM SHALL publish `graph.edge_added`, `graph.node_updated` or `graph.setting_changed` on the mission stream.
5. WHEN `PUT /api/v1/settings/roles/{role}` is called, THE SYSTEM SHALL validate the bounds, require `expected_version` to match, store a new version with author and reason, write an audit row, and apply the values to the next launch of that role.
6. IF `expected_version` is stale, THEN THE SYSTEM SHALL answer 409 `SETTINGS_VERSION_CONFLICT` and change nothing.
7. IF a model is not in the gateway `GET /api/models` list, THEN THE SYSTEM SHALL answer 422 `INVALID_MODEL`. IF the gateway cannot answer, THEN THE SYSTEM SHALL answer 503 `GATEWAY_UNAVAILABLE`.
8. IF a role has spent its budget ceiling in a mission, THEN THE SYSTEM SHALL refuse to launch that role again for the mission (409 `ROLE_BUDGET_EXCEEDED`).
9. WHEN `POST /api/v1/settings/acl/grants` or `DELETE /api/v1/settings/acl/grants/{id}` is called, THE SYSTEM SHALL accept only the Master or the human owner, validate role, zone, normalized path and mode, write an audit row and publish an event.
10. IF a grant targets a non-branch zone, a protected baseline path, a secret-like path or a write by the Mission Guardian, THEN THE SYSTEM SHALL refuse it.
11. WHEN a human owner or the Master resolves a permission decision that did not approve access, THE SYSTEM SHALL apply the backend policy ceiling, record one resolution per decision, and answer 409 for a second attempt.
12. WHEN a human owner or the Master enforces a stage gate from the graph, THE SYSTEM SHALL evaluate it through the existing gate and answer 409 `STAGE_GATE_BLOCKED` when blocked.

## Correctness properties

- Real data only: the graph holds no stored or demo data and is rebuilt from rows on every request.
- Authorization in the backend: every state change needs the Master or the human owner; every other role, including the Guardian, is refused with 403.
- Guardian stays read and report only, including through grants.
- Deny by default: the seven zones are unchanged and grants never cover charter, decisions, baseline or secret paths.
- Auditable: every settings, grant and resolution change leaves an audit row with actor and detail.
- Exact money: budget ceilings and costs are Decimal values, never floats.
- Settings never rewrite `/agents/*.json`; they apply in the launcher and the orchestration loops.
