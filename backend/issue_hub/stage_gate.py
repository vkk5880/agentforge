"""Master stage gate and independent fresh-session re-verification of fixed issues."""

import hashlib
import json
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.contracts import AgentTaskPacket, AuthorizedNoteSlice, UntrustedContentItem
from backend.contracts.issues import (
    IssueRecord,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
)
from backend.contracts.permissions import HubZone
from backend.db.models import Base, UTCDateTime, utcnow
from backend.issue_hub.repository import IllegalIssueTransitionError, IssueHubRepository
from backend.knowledge_hub import KnowledgeHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol

S = IssueStatus
VERIFIER_SCHEMA = {"passed": "boolean", "summary": "string"}
_VERIFIER_INSTRUCTIONS = (
    "Independently verify whether the claimed fix resolves the reported issue against the "
    "acceptance criteria. Report concrete remaining defects."
)
_ACTIVE_MANDATORY = frozenset({S.OPEN, S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS})
_UNDECIDED_OPTIONAL = frozenset({S.OPEN, S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS, S.BLOCKED})


class StageGateBlockedError(Exception):
    def __init__(self, evaluation: "StageGateEvaluation") -> None:
        super().__init__(evaluation.summary)
        self.evaluation = evaluation


class StageGateAuditRow(Base):
    """Hash-chained: each row commits to the digest of the previous row for the mission."""

    __tablename__ = "mission_stage_gate_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    audit_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    target_stage: Mapped[str] = mapped_column(String(64))
    master_run_id: Mapped[str] = mapped_column(String(128))
    passed: Mapped[bool] = mapped_column(Boolean)
    evaluation_json: Mapped[str] = mapped_column(Text)
    prev_digest: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class StageGateEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    target_stage: str
    blocking_issue_ids: list[str]
    unverified_fixed_ids: list[str]
    undecided_optional_ids: list[str]
    requires_user_approval_ids: list[str]
    summary: str


class IssueVerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    issue_id: str
    passed: bool
    new_status: IssueStatus
    verifier_run_id: str
    summary: str
    defect_notes: list[str]


class VerifierVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    passed: bool
    summary: str = ""
    defect_notes: list[str] = Field(default_factory=list)


def _chain_digest(prev: str, payload: str) -> str:
    return hashlib.sha256(f"{prev}\n{payload}".encode()).hexdigest()


class MasterStageIssueGate:
    def __init__(self, session: AsyncSession, launcher: AgentLauncherProtocol) -> None:
        self._session = session
        self._launcher = launcher
        self._issues = IssueHubRepository(session)
        self._hub = KnowledgeHubRepository(session)

    async def verify_fixed_issue(self, mission_id: str, issue_id: str) -> IssueVerificationResult:
        issue = await self._issues.get_issue(mission_id, issue_id)
        if issue.status is not S.FIXED:
            raise IllegalIssueTransitionError(
                f"only FIXED issues can be verified, issue is {issue.status.value}"
            )
        packet = await self._build_packet(mission_id, issue)
        result = await self._launcher.launch_fresh_agent(packet, VerifierVerdict)
        verdict = VerifierVerdict.model_validate(result.structured_output)
        verifier_id = f"verifier-{result.run_id}"
        await self._issues.transition_issue(
            mission_id,
            issue_id,
            IssueTransitionRequest(
                to_status=S.VERIFYING,
                actor_agent_id=verifier_id,
                actor_run_id=result.run_id,
                actor_role="VERIFIER",
            ),
        )
        final = S.RESOLVED if verdict.passed else S.REOPENED
        defects = (
            [] if verdict.passed else (verdict.defect_notes or [verdict.summary or "rejected"])
        )
        updated = await self._issues.transition_issue(
            mission_id,
            issue_id,
            IssueTransitionRequest(
                to_status=final,
                actor_agent_id=verifier_id,
                actor_run_id=result.run_id,
                actor_role="VERIFIER",
                note="; ".join(defects),
            ),
        )
        return IssueVerificationResult(
            issue_id=issue_id,
            passed=verdict.passed,
            new_status=updated.status,
            verifier_run_id=result.run_id,
            summary=verdict.summary or result.summary,
            defect_notes=defects,
        )

    async def evaluate_stage_gate(
        self, mission_id: str, target_stage: str, master_run_id: str
    ) -> StageGateEvaluation:
        issues = [
            i
            for i in await self._issues.list_issues(mission_id)
            if i.stage_gate in (None, target_stage)
        ]
        blocking: list[str] = []
        unverified: list[str] = []
        undecided: list[str] = []
        approvals: list[str] = []
        for issue in issues:
            mandatory = issue.severity is IssueSeverity.MANDATORY
            informational = issue.severity is IssueSeverity.INFORMATIONAL
            if issue.status in (S.FIXED, S.VERIFYING):
                unverified.append(issue.issue_id)
            elif mandatory and issue.status in _ACTIVE_MANDATORY:
                blocking.append(issue.issue_id)
            elif issue.status in (S.BLOCKED, S.REOPENED) and not informational:
                blocking.append(issue.issue_id)
            elif issue.status is S.OPEN and informational:
                undecided.append(issue.issue_id)
            elif (
                issue.severity is IssueSeverity.OPTIONAL
                and issue.status in _UNDECIDED_OPTIONAL
                and issue.deferred_to_stage is None
            ):
                undecided.append(issue.issue_id)
            if issue.status is S.WAIVED and mandatory and not issue.user_approved:
                approvals.append(issue.issue_id)
        passed = not (blocking or unverified or undecided or approvals)
        evaluation = StageGateEvaluation(
            passed=passed,
            target_stage=target_stage,
            blocking_issue_ids=blocking,
            unverified_fixed_ids=unverified,
            undecided_optional_ids=undecided,
            requires_user_approval_ids=approvals,
            summary=self._summary(
                target_stage, len(issues), blocking, unverified, undecided, approvals
            ),
        )
        await self._audit(mission_id, master_run_id, evaluation)
        return evaluation

    async def enforce_stage_gate(
        self, mission_id: str, target_stage: str, master_run_id: str
    ) -> StageGateEvaluation:
        evaluation = await self.evaluate_stage_gate(mission_id, target_stage, master_run_id)
        if not evaluation.passed:
            await self._session.commit()  # keep the audit row of the blocked attempt
            raise StageGateBlockedError(evaluation)
        return evaluation

    @staticmethod
    def _summary(
        stage: str,
        total: int,
        blocking: list[str],
        unverified: list[str],
        undecided: list[str],
        approvals: list[str],
    ) -> str:
        if not (blocking or unverified or undecided or approvals):
            return f"Stage {stage} may proceed: {total} issue(s) reviewed, none outstanding."
        return (
            f"Stage {stage} is blocked: {len(blocking)} unresolved, {len(unverified)} awaiting "
            f"independent verification, {len(undecided)} without a decision, "
            f"{len(approvals)} waiver(s) lacking user approval."
        )

    async def _audit(
        self, mission_id: str, master_run_id: str, evaluation: StageGateEvaluation
    ) -> None:
        prev = await self._session.scalar(
            select(StageGateAuditRow.digest)
            .where(StageGateAuditRow.mission_id == mission_id)
            .order_by(StageGateAuditRow.id.desc())
            .limit(1)
        )
        payload = evaluation.model_dump_json()
        previous = prev or "0" * 64
        self._session.add(
            StageGateAuditRow(
                audit_id=uuid4().hex,
                mission_id=mission_id,
                target_stage=evaluation.target_stage,
                master_run_id=master_run_id,
                passed=evaluation.passed,
                evaluation_json=payload,
                prev_digest=previous,
                digest=_chain_digest(previous, payload),
            )
        )
        await self._session.flush()

    async def list_audits(self, mission_id: str) -> list[StageGateAuditRow]:
        rows = await self._session.scalars(
            select(StageGateAuditRow)
            .where(StageGateAuditRow.mission_id == mission_id)
            .order_by(StageGateAuditRow.id)
        )
        return list(rows)

    async def _build_packet(self, mission_id: str, issue: IssueRecord) -> AgentTaskPacket:
        criteria = await self._acceptance_criteria(mission_id)
        facts = {
            "issue_id": issue.issue_id,
            "issue_type": issue.issue_type.value,
            "severity": issue.severity.value,
            "fix_artifact_refs": issue.fix_artifact_refs,
        }
        facts_json = json.dumps(facts, sort_keys=True)
        return AgentTaskPacket(
            packet_id=f"verify-{uuid4().hex}",
            mission_id=mission_id,
            task_id=f"verify-{issue.issue_id}",
            agent_role="verifier",
            role_instructions=_VERIFIER_INSTRUCTIONS,
            objective=f"{_VERIFIER_INSTRUCTIONS}\n\nIssue facts:\n{facts_json}",
            authorized_notes=[
                AuthorizedNoteSlice(
                    note_id="acceptance-criteria",
                    path=HubZone.MISSION_CHARTER.value,
                    content="\n".join(criteria) or "(no acceptance criteria recorded)",
                )
            ],
            evidence_refs=list(issue.evidence_refs) + list(issue.fix_artifact_refs),
            charter_constraints=[],
            expected_output_schema=dict(VERIFIER_SCHEMA),
            allowed_write_scopes=[],
            untrusted_sources=[
                UntrustedContentItem(
                    source_id=f"issue-{issue.issue_id}",
                    content=f"{issue.title}\n{issue.description}\n{issue.recommended_action}",
                    origin=issue.opened_by_agent_id,
                )
            ],
        )

    async def _acceptance_criteria(self, mission_id: str) -> list[str]:
        charter = await self._hub.read_artifact(
            mission_id, HubZone.MISSION_CHARTER.value, "charter"
        )
        if charter is None:
            return []
        try:
            data = json.loads(charter.content)
        except ValueError:
            return []
        values = data.get("acceptance_criteria") if isinstance(data, dict) else None
        return [str(v) for v in values] if isinstance(values, list) else []
