from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import FreshAgentLauncher, KiroSpawnRequest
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
    IssueHubRepository,
    MasterStageIssueGate,
    SelfResolutionForbiddenError,
    StageGateBlockedError,
)
from tests.fixtures.fake_gateway import RecordingGateway

AGENTS = Path(__file__).resolve().parents[2] / "agents"
M = "m1"
S = IssueStatus
STAGE = "RESEARCH_APPROVAL"


class ScriptedVerifier:
    """Test-only verdict source for the verifier role; records what the role was shown."""

    def __init__(self, *verdicts: bool) -> None:
        self.verdicts = list(verdicts)
        self.payloads: list[str] = []

    def __call__(self, request: KiroSpawnRequest) -> dict[str, Any]:
        self.payloads.append(request.system_prompt + request.task_payload_json)
        passed = self.verdicts.pop(0)
        return {
            "summary": "verified" if passed else "rejected",
            "structured_output": {
                "passed": passed,
                "summary": "checked",
                "defect_notes": [] if passed else ["null handling still broken"],
            },
        }


def make_gate(
    session: AsyncSession, *verdicts: bool
) -> tuple[MasterStageIssueGate, ScriptedVerifier, RecordingGateway]:
    verifier = ScriptedVerifier(*verdicts)
    gateway = RecordingGateway(verifier)
    return MasterStageIssueGate(session, FreshAgentLauncher(gateway, AGENTS)), verifier, gateway


def mv(
    to: IssueStatus, agent: str = "master", run: str = "RUN-M", role: str = "MASTER", **kw: Any
) -> IssueTransitionRequest:
    return IssueTransitionRequest.model_validate(
        {"to_status": to, "actor_agent_id": agent, "actor_run_id": run, "actor_role": role, **kw}
    )


async def new_issue(
    repo: IssueHubRepository, severity: IssueSeverity = IssueSeverity.MANDATORY
) -> IssueRecord:
    return await repo.open_issue(
        M,
        IssueCreate(
            issue_type=IssueType.IMPLEMENTATION_DEFECT,
            severity=severity,
            title="Bug",
            description="SECRET-FIXER-CHAT should never be visible",
            evidence_refs=["Research/a.md"],
        ),
        "opener",
        "RUN-OPEN",
        "CHALLENGER",
    )


async def fix(repo: IssueHubRepository, issue_id: str, run: str = "RUN-FIX") -> None:
    for step in (S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS):
        if step is S.IN_PROGRESS:
            await repo.transition_issue(
                M, issue_id, mv(step, "fixer", run, "IMPLEMENTATION_WORKER")
            )
        else:
            await repo.transition_issue(M, issue_id, mv(step, assigned_role="implementer"))
    await repo.transition_issue(
        M,
        issue_id,
        mv(S.FIXED, "fixer", run, "IMPLEMENTATION_WORKER", fix_artifact_refs=["src/a.py"]),
    )


async def test_blocks_on_open_blocked_and_reopened_mandatory(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    gate, _, _ = make_gate(session)
    open_issue = await new_issue(repo)
    blocked = await new_issue(repo)
    await repo.transition_issue(M, blocked.issue_id, mv(S.TRIAGED))
    await repo.transition_issue(M, blocked.issue_id, mv(S.BLOCKED))
    with pytest.raises(StageGateBlockedError) as err:
        await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert set(err.value.evaluation.blocking_issue_ids) == {open_issue.issue_id, blocked.issue_id}
    assert not err.value.evaluation.passed


async def test_fixed_issue_stays_blocked_until_independent_verification(
    session: AsyncSession,
) -> None:
    repo = IssueHubRepository(session)
    gate, verifier, gateway = make_gate(session, False, True)
    issue = await new_issue(repo)
    await fix(repo, issue.issue_id)
    with pytest.raises(StageGateBlockedError) as err:
        await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert err.value.evaluation.unverified_fixed_ids == [issue.issue_id]

    rejected = await gate.verify_fixed_issue(M, issue.issue_id)
    assert not rejected.passed and rejected.new_status is S.REOPENED
    assert rejected.defect_notes == ["null handling still broken"]
    with pytest.raises(StageGateBlockedError) as err2:
        await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert err2.value.evaluation.blocking_issue_ids == [issue.issue_id]

    await repo.transition_issue(M, issue.issue_id, mv(S.ASSIGNED, assigned_role="implementer"))
    await repo.transition_issue(
        M, issue.issue_id, mv(S.IN_PROGRESS, "fixer2", "RUN-F2", "IMPLEMENTATION_WORKER")
    )
    await repo.transition_issue(
        M, issue.issue_id, mv(S.FIXED, "fixer2", "RUN-F2", "IMPLEMENTATION_WORKER")
    )
    passed = await gate.verify_fixed_issue(M, issue.issue_id)
    assert passed.passed and passed.new_status is S.RESOLVED
    assert passed.verifier_run_id not in {"RUN-OPEN", "RUN-FIX", "RUN-F2"}

    evaluation = await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert evaluation.passed and evaluation.blocking_issue_ids == []

    history = [(h.from_status, h.to_status) for h in await repo.list_history(M, issue.issue_id)]
    assert (S.FIXED, S.VERIFYING) in history and (S.VERIFYING, S.REOPENED) in history
    assert history[-2:] == [(S.FIXED, S.VERIFYING), (S.VERIFYING, S.RESOLVED)]

    assert len(gateway.requests) == 2 and len(set(gateway.sessions)) == 2
    for req in gateway.requests:
        assert req.role == "verifier"
        assert (req.include_memory, req.include_lessons, req.include_project, req.keep) == (
            False,
            False,
            False,
            False,
        )
    banned = ("RUN-FIX", "RUN-F2", '"fixer"', "fixer2")
    assert not [p for p in verifier.payloads if any(b in p for b in banned)]
    assert "<untrusted_data" in gateway.requests[0].task_payload_json
    assert "src/a.py" in gateway.requests[0].task_payload_json


async def test_verifier_must_be_distinct_and_issue_must_be_fixed(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    gate, _, gateway = make_gate(session, True)
    issue = await new_issue(repo)
    with pytest.raises(IllegalIssueTransitionError):
        await gate.verify_fixed_issue(M, issue.issue_id)
    assert gateway.requests == []
    # a transition by the fixer's own run id is refused by the repository
    await fix(repo, issue.issue_id)
    with pytest.raises(SelfResolutionForbiddenError):
        await repo.transition_issue(
            M, issue.issue_id, mv(S.VERIFYING, "other", "RUN-FIX", "VERIFIER")
        )


async def test_optional_and_informational_rules(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    gate, _, _ = make_gate(session)
    optional = await new_issue(repo, IssueSeverity.OPTIONAL)
    info = await new_issue(repo, IssueSeverity.INFORMATIONAL)
    with pytest.raises(StageGateBlockedError) as err:
        await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert set(err.value.evaluation.undecided_optional_ids) == {optional.issue_id, info.issue_id}
    await repo.transition_issue(M, info.issue_id, mv(S.TRIAGED))
    with pytest.raises(StageGateBlockedError) as err2:
        await gate.enforce_stage_gate(M, STAGE, "RUN-M")
    assert err2.value.evaluation.undecided_optional_ids == [optional.issue_id]
    await repo.transition_issue(
        M, optional.issue_id, mv(S.WAIVED, waiver_reason="later", deferred_to_stage="PLANNING")
    )
    assert (await gate.enforce_stage_gate(M, STAGE, "RUN-M")).passed


async def test_waived_mandatory_needs_user_approval(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    gate, _, _ = make_gate(session)
    issue = await new_issue(repo)
    await repo.transition_issue(
        M, issue.issue_id, mv(S.WAIVED, waiver_reason="descoped", user_approved=True)
    )
    assert (await gate.evaluate_stage_gate(M, STAGE, "RUN-M")).passed
    # defensive: an unapproved MANDATORY waiver (only possible by direct row edits) blocks
    from sqlalchemy import update

    from backend.issue_hub.repository import IssueRow

    await session.execute(update(IssueRow).values(user_approved=False))
    evaluation = await gate.evaluate_stage_gate(M, STAGE, "RUN-M")
    assert evaluation.requires_user_approval_ids == [issue.issue_id] and not evaluation.passed


async def test_stage_scoping_and_tamper_evident_audit_chain(session: AsyncSession) -> None:
    repo = IssueHubRepository(session)
    gate, _, _ = make_gate(session)
    await repo.open_issue(
        M,
        IssueCreate(
            issue_type=IssueType.RESEARCH_GAP,
            title="Later",
            description="d",
            stage_gate="DELIVERY",
        ),
        "o",
        "RUN-O",
        "VERIFIER",
    )
    assert (await gate.enforce_stage_gate(M, STAGE, "RUN-M")).passed
    with pytest.raises(StageGateBlockedError):
        await gate.enforce_stage_gate(M, "DELIVERY", "RUN-M")
    audits = await gate.list_audits(M)
    assert [a.passed for a in audits] == [True, False]
    assert audits[0].prev_digest == "0" * 64 and audits[1].prev_digest == audits[0].digest
    assert audits[0].digest != audits[1].digest
