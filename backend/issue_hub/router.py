"""Maps Master triage decisions to disposable specialist roles."""

from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.issues import (
    IssueRouteDecision,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.issue_hub.repository import (
    IllegalIssueTransitionError,
    IssueHubRepository,
)

SPECIALIST_BY_TYPE: dict[IssueType, str] = {
    IssueType.RESEARCH_GAP: "researcher",
    IssueType.UNSUPPORTED_CLAIM: "research-fixer",
    IssueType.BETTER_ALTERNATIVE: "researcher",
    IssueType.MISSING_DEPENDENCY: "researcher",
    IssueType.IMPLEMENTATION_DEFECT: "implementer",
    IssueType.SECURITY_VULNERABILITY: "security-agent",
    IssueType.MISSION_DRIFT: "architect",
    IssueType.ARCHITECTURE_CHANGE: "architect",
    IssueType.PLAN_DECOMPOSITION: "implementation-planner",
    IssueType.PERMISSION_ESCALATION: "permission-agent",
    IssueType.TEST_CHANGE: "implementation-planner",
}
FIXER_ROLES: frozenset[str] = frozenset(SPECIALIST_BY_TYPE.values()) | {"implementer"}


class IssueAuthorityError(Exception):
    """Triage and routing are reserved for the Master."""


class IssueRoutingError(IllegalIssueTransitionError):
    pass


class SpecialistIssueRouter:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = IssueHubRepository(session)

    async def triage_and_route(
        self,
        mission_id: str,
        issue_id: str,
        master_run_id: str,
        severity: IssueSeverity,
        target_override: str | None = None,
        *,
        actor_role: str = "MASTER",
        master_agent_id: str = "master",
    ) -> IssueRouteDecision:
        if actor_role != "MASTER":
            raise IssueAuthorityError("only the MASTER may triage and route issues")
        issue = await self._repo.get_issue(mission_id, issue_id)
        target = (
            target_override if target_override is not None else SPECIALIST_BY_TYPE[issue.issue_type]
        )
        if target not in FIXER_ROLES:
            raise IssueRoutingError(f"{target!r} is not an eligible fixing specialist")
        if issue.status is not IssueStatus.TRIAGED:
            await self._repo.transition_issue(
                mission_id,
                issue_id,
                IssueTransitionRequest(
                    to_status=IssueStatus.TRIAGED,
                    actor_agent_id=master_agent_id,
                    actor_run_id=master_run_id,
                    actor_role=actor_role,
                    severity=severity,
                ),
            )
        assigned = await self._repo.transition_issue(
            mission_id,
            issue_id,
            IssueTransitionRequest(
                to_status=IssueStatus.ASSIGNED,
                actor_agent_id=master_agent_id,
                actor_run_id=master_run_id,
                actor_role=actor_role,
                assigned_role=target,
            ),
        )
        return IssueRouteDecision(
            issue_id=issue_id,
            target_specialist_role=target,
            assigned_severity=severity,
            new_status=assigned.status,
        )
