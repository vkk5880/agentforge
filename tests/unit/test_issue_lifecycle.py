import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.issues import (
    IssueCreate,
    IssueRecord,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.issue_hub import (
    IllegalIssueTransitionError,
    IssueAuthorityError,
    IssueHubRepository,
    IssueNotFoundError,
    IssueRoutingError,
    SelfResolutionForbiddenError,
    SpecialistIssueRouter,
    WaiverRequirementError,
)
from backend.issue_hub.repository import ALLOWED_TRANSITIONS

M = "m1"
S = IssueStatus


def create(
    issue_type: IssueType = IssueType.IMPLEMENTATION_DEFECT,
    severity: IssueSeverity = IssueSeverity.MANDATORY,
) -> IssueCreate:
    return IssueCreate(
        issue_type=issue_type,
        severity=severity,
        title="Gap",
        description="Something is wrong",
        evidence_refs=["Research/Auth/a.md"],
        affected_task_id="T-1",
        recommended_action="fix it",
    )


def move(
    to: IssueStatus,
    agent: str = "master",
    run: str = "RUN-M",
    role: str = "MASTER",
    **extra: object,
) -> IssueTransitionRequest:
    return IssueTransitionRequest.model_validate(
        {
            "to_status": to,
            "actor_agent_id": agent,
            "actor_run_id": run,
            "actor_role": role,
            **extra,
        }
    )


async def open_issue(
    repo: IssueHubRepository,
    role: str = "RESEARCH_WORKER",
    severity: IssueSeverity = IssueSeverity.MANDATORY,
) -> IssueRecord:
    return await repo.open_issue(M, create(severity=severity), "opener", "RUN-OPEN", role)


async def to_fixed(repo: IssueHubRepository, issue_id: str) -> None:
    await repo.transition_issue(M, issue_id, move(S.TRIAGED))
    await repo.transition_issue(M, issue_id, move(S.ASSIGNED, assigned_role="implementer"))
    await repo.transition_issue(
        M, issue_id, move(S.IN_PROGRESS, "fixer", "RUN-FIX", "IMPLEMENTATION_WORKER")
    )
    await repo.transition_issue(
        M,
        issue_id,
        move(S.FIXED, "fixer", "RUN-FIX", "IMPLEMENTATION_WORKER", fix_artifact_refs=["src/x.py"]),
    )


async def test_any_role_can_open_issues(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    guardian = await repo.open_issue(
        M, create(IssueType.MISSION_DRIFT), "guardian", "RUN-G", "MISSION_GUARDIAN"
    )
    impl = await repo.open_issue(
        M, create(IssueType.ARCHITECTURE_CHANGE), "impl", "RUN-I", "IMPLEMENTATION_WORKER"
    )
    assert guardian.status is S.OPEN and guardian.evidence_refs == ["Research/Auth/a.md"]
    assert impl.affected_task_id == "T-1" and impl.recommended_action == "fix it"
    assert guardian.opened_by_role == "MISSION_GUARDIAN"
    assert len(await repo.list_issues(M)) == 2


async def test_full_lifecycle_with_audit_trail_and_reopen(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    issue = await open_issue(repo)
    await to_fixed(repo, issue.issue_id)
    verifying = await repo.transition_issue(
        M, issue.issue_id, move(S.VERIFYING, "ver", "RUN-V", "VERIFIER")
    )
    assert verifying.verified_by_run_id == "RUN-V" and verifying.fixed_by_run_id == "RUN-FIX"
    reopened = await repo.transition_issue(
        M, issue.issue_id, move(S.REOPENED, "ver", "RUN-V", "VERIFIER", note="still broken")
    )
    assert reopened.status is S.REOPENED
    await repo.transition_issue(M, issue.issue_id, move(S.ASSIGNED, assigned_role="implementer"))
    await repo.transition_issue(
        M, issue.issue_id, move(S.IN_PROGRESS, "fixer2", "RUN-F2", "IMPLEMENTATION_WORKER")
    )
    await repo.transition_issue(
        M, issue.issue_id, move(S.FIXED, "fixer2", "RUN-F2", "IMPLEMENTATION_WORKER")
    )
    await repo.transition_issue(M, issue.issue_id, move(S.VERIFYING, "ver2", "RUN-V2", "VERIFIER"))
    done = await repo.transition_issue(
        M, issue.issue_id, move(S.RESOLVED, "ver2", "RUN-V2", "VERIFIER")
    )
    assert done.status is S.RESOLVED
    history = await repo.list_history(M, issue.issue_id)
    chain = [(h.from_status, h.to_status) for h in history]
    assert chain[0] == (S.OPEN, S.TRIAGED) and chain[-1] == (S.VERIFYING, S.RESOLVED)
    assert len(history) == 11 and all(h.created_at for h in history)
    assert history[3].actor_run_id == "RUN-FIX"


@pytest.mark.parametrize(
    "path",
    [[S.RESOLVED], [S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS, S.RESOLVED], [S.FIXED], [S.VERIFYING]],
)
async def test_illegal_shortcuts_rejected(session: AsyncSession, path: list[IssueStatus]) -> None:
    repo = IssueHubRepository(session)
    issue = await open_issue(repo)
    with pytest.raises(IllegalIssueTransitionError):
        for step in path:
            await repo.transition_issue(
                M,
                issue.issue_id,
                move(step, "x", "RUN-X", "VERIFIER" if step is S.RESOLVED else "MASTER"),
            )


async def test_fixed_to_resolved_is_illegal_for_independent_actor(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    issue = await open_issue(repo)
    await to_fixed(repo, issue.issue_id)
    with pytest.raises(IllegalIssueTransitionError):
        await repo.transition_issue(M, issue.issue_id, move(S.RESOLVED, "ver", "RUN-V", "VERIFIER"))


async def test_every_edge_matches_the_state_machine(session: AsyncSession) -> None:
    assert set(ALLOWED_TRANSITIONS) == set(IssueStatus) and len(IssueStatus) == 10
    assert ALLOWED_TRANSITIONS[S.RESOLVED] == frozenset() == ALLOWED_TRANSITIONS[S.WAIVED]
    assert ALLOWED_TRANSITIONS[S.VERIFYING] == {S.RESOLVED, S.REOPENED}


@pytest.mark.parametrize(
    ("agent", "run"),
    [("opener", "RUN-NEW"), ("fresh", "RUN-OPEN"), ("fixer", "RUN-NEW"), ("fresh", "RUN-FIX")],
)
async def test_self_resolution_forbidden_from_every_state(
    session: AsyncSession, agent: str, run: str
) -> None:
    repo = IssueHubRepository(session)
    issue = await open_issue(repo)
    await to_fixed(repo, issue.issue_id)
    with pytest.raises(SelfResolutionForbiddenError):
        await repo.transition_issue(M, issue.issue_id, move(S.RESOLVED, agent, run, "VERIFIER"))
    with pytest.raises(SelfResolutionForbiddenError):
        await repo.transition_issue(M, issue.issue_id, move(S.VERIFYING, agent, run, "VERIFIER"))
    await repo.transition_issue(M, issue.issue_id, move(S.VERIFYING, "ver", "RUN-V", "VERIFIER"))
    with pytest.raises(SelfResolutionForbiddenError):
        await repo.transition_issue(M, issue.issue_id, move(S.RESOLVED, agent, run, "VERIFIER"))
    assert (await repo.get_issue(M, issue.issue_id)).status is S.VERIFYING


async def test_oversight_roles_never_act_as_fixers(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    issue = await open_issue(repo)
    await repo.transition_issue(M, issue.issue_id, move(S.TRIAGED))
    for role in ("MISSION_GUARDIAN", "VERIFIER", "CHALLENGER"):
        with pytest.raises(IllegalIssueTransitionError):
            await repo.transition_issue(M, issue.issue_id, move(S.ASSIGNED, "g", "R", role))
    with pytest.raises(IllegalIssueTransitionError):
        await repo.transition_issue(M, issue.issue_id, move(S.ASSIGNED, assigned_role="verifier"))


async def test_waiver_governance(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    mandatory = await open_issue(repo)
    optional = await open_issue(repo, severity=IssueSeverity.OPTIONAL)
    bad_attempts = [
        move(S.WAIVED, "w", "R", "SUBMASTER", waiver_reason="why", user_approved=True),
        move(S.WAIVED, waiver_reason="", user_approved=True),
        move(S.WAIVED, waiver_reason="descoped"),
    ]
    for attempt in bad_attempts:
        with pytest.raises(WaiverRequirementError):
            await repo.transition_issue(M, mandatory.issue_id, attempt)
    ok = await repo.transition_issue(
        M, mandatory.issue_id, move(S.WAIVED, waiver_reason="descoped", user_approved=True)
    )
    assert ok.status is S.WAIVED and ok.user_approved and ok.waiver_reason == "descoped"
    waived = await repo.transition_issue(
        M, optional.issue_id, move(S.WAIVED, waiver_reason="later", deferred_to_stage="PLANNING")
    )
    assert waived.deferred_to_stage == "PLANNING" and not waived.user_approved


async def test_list_filters_and_missing_issue(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    a = await open_issue(repo)
    await open_issue(repo, severity=IssueSeverity.OPTIONAL)
    await repo.transition_issue(M, a.issue_id, move(S.TRIAGED))
    assert len(await repo.list_issues(M, statuses=[S.TRIAGED])) == 1
    assert len(await repo.list_issues(M, severity=IssueSeverity.OPTIONAL)) == 1
    assert await repo.list_issues("other") == []
    assert await repo.list_issues(M, stage_gate="X") == []
    with pytest.raises(IssueNotFoundError):
        await repo.transition_issue(M, "ghost", move(S.TRIAGED))
    with pytest.raises(IssueNotFoundError):
        await repo.transition_issue("other", a.issue_id, move(S.TRIAGED))


@pytest.mark.parametrize(
    ("issue_type", "role"),
    [
        (IssueType.RESEARCH_GAP, "researcher"),
        (IssueType.ARCHITECTURE_CHANGE, "architect"),
        (IssueType.SECURITY_VULNERABILITY, "security-agent"),
        (IssueType.PLAN_DECOMPOSITION, "implementation-planner"),
        (IssueType.PERMISSION_ESCALATION, "permission-agent"),
        (IssueType.IMPLEMENTATION_DEFECT, "implementer"),
        (IssueType.UNSUPPORTED_CLAIM, "research-fixer"),
    ],
)
async def test_router_maps_issue_types(
    session: AsyncSession, issue_type: IssueType, role: str
) -> None:
    repo = IssueHubRepository(session)
    router = SpecialistIssueRouter(session)
    issue = await repo.open_issue(M, create(issue_type), "o", "RUN-O", "VERIFIER")
    decision = await router.triage_and_route(M, issue.issue_id, "RUN-M", IssueSeverity.MANDATORY)
    assert decision.target_specialist_role == role and decision.new_status is S.ASSIGNED
    stored = await repo.get_issue(M, issue.issue_id)
    assert stored.assigned_role == role and stored.status is S.ASSIGNED


async def test_router_guards(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    router = SpecialistIssueRouter(session)
    issue = await open_issue(repo)
    with pytest.raises(IssueAuthorityError):
        await router.triage_and_route(
            M, issue.issue_id, "R", IssueSeverity.OPTIONAL, actor_role="SUBMASTER"
        )
    for bad in ("mission-guardian", "verifier", "challenger", "nobody"):
        with pytest.raises(IssueRoutingError):
            await router.triage_and_route(
                M, issue.issue_id, "R", IssueSeverity.OPTIONAL, target_override=bad
            )
    assert (await repo.get_issue(M, issue.issue_id)).status is S.OPEN
    decision = await router.triage_and_route(
        M, issue.issue_id, "R", IssueSeverity.OPTIONAL, target_override="architect"
    )
    assert decision.assigned_severity is IssueSeverity.OPTIONAL
    assert (await repo.get_issue(M, issue.issue_id)).severity is IssueSeverity.OPTIONAL
    with pytest.raises(IllegalIssueTransitionError):
        await router.triage_and_route(M, issue.issue_id, "R", IssueSeverity.OPTIONAL)
