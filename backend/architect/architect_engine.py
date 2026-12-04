"""Mandatory fresh Architect: design, independent review and the versioned structural lock."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Index, Integer, String, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.agent_runtime import OutputValidationError
from backend.contracts import AuthorizedNoteSlice
from backend.contracts.architecture import (
    ArchitectureAlreadyLockedError,
    ArchitectureLockRecord,
    ArchitectureNotLockedError,
    ArchitectureReviewVerdict,
    ArchitectureSpec,
    StaleArchitectureVersionError,
)
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import AccessAction, AgentRole, HubZone
from backend.db.models import Base, UTCDateTime, utcnow
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import SummaryNoteService, SummaryNoteWrite
from backend.knowledge_hub.summary_notes import MAX_SUMMARY_CHARS
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    charter_context,
    clamp,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    scoped_access,
    write_json,
)
from backend.research_engine.integrator import DECISIONS_PATH, PACKAGE_PATH

SPEC_SCHEMA = {
    "summary": "string",
    "modules": "array",
    "contract_edges": "array",
    "data_flow": "string",
    "db_schema": "string",
    "dependencies": "array",
    "security_notes": "string",
}
REVIEW_SCHEMA = {"verdict": "string", "defects": "array", "notes": "string"}
DESIGN_INSTRUCTIONS = (
    "Design the system architecture for the mission charter and the approved research. Define "
    "module boundaries with owned paths, inter-module contracts, data flow, database schema, "
    "dependencies and security. Do not write implementation code."
)
REVIEW_INSTRUCTIONS = (
    "Independently review the candidate architecture against the mission charter and the "
    "research summaries. Answer PASS only when every charter requirement maps to a module and "
    "all contracts are consistent. Otherwise answer FAIL and list each defect."
)
LOCK_PATH_PREFIX = "architecture/lock_v"
SUMMARY_PATH = "Architecture"


class ArchitectureReviewFailedError(Exception):
    def __init__(self, issue_id: str, defects: list[str]) -> None:
        super().__init__(f"architecture review failed: {'; '.join(defects)}")
        self.issue_id = issue_id
        self.defects = defects


class ArchitectureLockRow(Base):
    __tablename__ = "architecture_locks"
    __table_args__ = (
        Index("uq_architecture_lock_version", "mission_id", "arch_version", unique=True),
        Index(
            "uq_architecture_single_locked",
            "mission_id",
            unique=True,
            sqlite_where=text("status = 'LOCKED'"),
            postgresql_where=text("status = 'LOCKED'"),
        ),
    )

    lock_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    arch_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    spec_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    verdict_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    charter_id: Mapped[str] = mapped_column(String(128), default="")
    research_package_id: Mapped[str] = mapped_column(String(128), default="")
    approved_by_master_run_id: Mapped[str] = mapped_column(String(128), default="")
    locked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class _ReviewOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verdict: str | None = None
    defects: list[str] = Field(default_factory=list)
    notes: str = ""


def _record(row: ArchitectureLockRow) -> ArchitectureLockRecord:
    return ArchitectureLockRecord(
        lock_id=row.lock_id,
        mission_id=row.mission_id,
        arch_version=row.arch_version,
        status=row.status,
        spec=ArchitectureSpec.model_validate(row.spec_json),
        reviewer_verdict=ArchitectureReviewVerdict.model_validate(row.verdict_json),
        locked_at=row.locked_at,
    )


class ArchitectAuthorityService:
    def __init__(self, session: AsyncSession, launcher: AgentLauncherProtocol) -> None:
        self._session = session
        self._launcher = launcher
        self._issues = IssueHubRepository(session)

    async def create_and_lock_initial_architecture(
        self,
        mission_id: str,
        charter_id: str,
        research_package_id: str,
        approved_by_master_run_id: str,
    ) -> ArchitectureLockRecord:
        if not approved_by_master_run_id.strip():
            raise ValueError("a Master approval run id is required to lock the architecture")
        if await self._active_row(mission_id) is not None:
            raise ArchitectureAlreadyLockedError(f"mission {mission_id} already has a lock")
        if await self._latest_version(mission_id) > 0:
            raise ArchitectureAlreadyLockedError("an architecture history already exists")
        notes = await self._research_notes(mission_id)
        spec = await self.run_design_pass(
            mission_id, f"{DESIGN_INSTRUCTIONS}\nCharter id: {charter_id}", notes
        )
        verdict = await self.run_review_pass(mission_id, spec, notes)
        if verdict.verdict != "PASS":
            await self._block(mission_id, verdict.defects, "initial architecture review failed")
        return await self.lock_version(
            mission_id,
            spec,
            verdict,
            approved_by_master_run_id,
            charter_id=charter_id,
            research_package_id=research_package_id,
        )

    async def run_design_pass(
        self,
        mission_id: str,
        objective: str,
        notes: list[AuthorizedNoteSlice],
        mode: str = "architecture-design",
    ) -> ArchitectureSpec:
        constraints, charter_notes = await charter_context(self._session, mission_id)
        result = await launch_role(
            self._launcher,
            role="architect",
            mode=mode,
            mission_id=mission_id,
            task_id=f"{mode}-{mission_id}",
            instructions=DESIGN_INSTRUCTIONS,
            objective=objective,
            notes=[*charter_notes, *notes],
            constraints=constraints,
            schema=SPEC_SCHEMA,
            output_model=ArchitectureSpec,
        )
        return ArchitectureSpec.model_validate(result.structured_output)

    async def run_review_pass(
        self,
        mission_id: str,
        spec: ArchitectureSpec,
        notes: list[AuthorizedNoteSlice],
        mode: str = "architecture-review",
    ) -> ArchitectureReviewVerdict:
        """Independent fresh session: sees only the candidate spec, charter and research."""
        constraints, charter_notes = await charter_context(self._session, mission_id)
        candidate = AuthorizedNoteSlice(
            note_id=f"candidate-{uuid4().hex[:12]}",
            path="candidate_architecture",
            content=spec.model_dump_json(),
        )
        try:
            result = await launch_role(
                self._launcher,
                role="architect",
                mode=mode,
                mission_id=mission_id,
                task_id=f"{mode}-{mission_id}",
                instructions=REVIEW_INSTRUCTIONS,
                objective=REVIEW_INSTRUCTIONS,
                notes=[*charter_notes, *notes, candidate],
                constraints=constraints,
                schema=REVIEW_SCHEMA,
                output_model=_ReviewOutput,
            )
            raw = _ReviewOutput.model_validate(result.structured_output)
            if raw.verdict not in ("PASS", "FAIL"):
                raise ValueError("review verdict must be PASS or FAIL")
            return ArchitectureReviewVerdict(
                verdict=raw.verdict,
                defects=raw.defects,
                notes=raw.notes,
            )
        except (ValidationError, ValueError, OutputValidationError) as exc:
            return ArchitectureReviewVerdict(
                verdict="FAIL", defects=[f"incomplete or inconsistent review: {exc}"[:500]]
            )

    async def lock_version(
        self,
        mission_id: str,
        spec: ArchitectureSpec,
        verdict: ArchitectureReviewVerdict,
        approved_by_master_run_id: str,
        *,
        charter_id: str = "",
        research_package_id: str = "",
    ) -> ArchitectureLockRecord:
        """Supersede the active lock (if any) and lock the next version in one transaction."""
        if verdict.verdict != "PASS":
            raise ValueError("only a PASS-reviewed architecture can be locked")
        await self._session.execute(
            update(ArchitectureLockRow)
            .where(ArchitectureLockRow.mission_id == mission_id)
            .where(ArchitectureLockRow.status == "LOCKED")
            .values(status="SUPERSEDED")
        )
        row = ArchitectureLockRow(
            lock_id=uuid4().hex,
            mission_id=mission_id,
            arch_version=await self._latest_version(mission_id) + 1,
            status="LOCKED",
            spec_json=spec.model_dump(mode="json"),
            verdict_json=verdict.model_dump(mode="json"),
            charter_id=charter_id,
            research_package_id=research_package_id,
            approved_by_master_run_id=approved_by_master_run_id,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        record = _record(row)
        await self._publish(record)
        return record

    async def get_active_lock(self, mission_id: str) -> ArchitectureLockRecord:
        row = await self._active_row(mission_id)
        if row is None:
            raise ArchitectureNotLockedError(f"mission {mission_id} has no LOCKED architecture")
        return _record(row)

    async def assert_version_current(
        self, mission_id: str, task_arch_version: int
    ) -> ArchitectureLockRecord:
        lock = await self.get_active_lock(mission_id)
        if task_arch_version != lock.arch_version:
            raise StaleArchitectureVersionError(task_arch_version, lock.arch_version)
        return lock

    async def list_locks(self, mission_id: str) -> list[ArchitectureLockRecord]:
        rows = await self._session.scalars(
            select(ArchitectureLockRow)
            .where(ArchitectureLockRow.mission_id == mission_id)
            .order_by(ArchitectureLockRow.arch_version)
        )
        return [_record(r) for r in rows]

    async def research_notes(self, mission_id: str) -> list[AuthorizedNoteSlice]:
        return await self._research_notes(mission_id)

    async def open_defect(self, mission_id: str, defects: list[str], title: str) -> str:
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=IssueType.ARCHITECTURE_CHANGE,
                severity=IssueSeverity.MANDATORY,
                title=clamp(title, 255),
                description=clamp("; ".join(defects) or title, 8000),
                recommended_action="Revise the architecture and re-run the independent review.",
            ),
            opened_by_agent_id="architect-authority-service",
            opened_by_run_id=f"architect-{mission_id}",
            opened_by_role="MASTER",
        )
        return issue.issue_id

    async def _block(self, mission_id: str, defects: list[str], title: str) -> None:
        issue_id = await self.open_defect(mission_id, defects, title)
        raise ArchitectureReviewFailedError(issue_id, defects)

    async def _active_row(self, mission_id: str) -> ArchitectureLockRow | None:
        return await self._session.scalar(
            select(ArchitectureLockRow).where(
                ArchitectureLockRow.mission_id == mission_id,
                ArchitectureLockRow.status == "LOCKED",
            )
        )

    async def _latest_version(self, mission_id: str) -> int:
        rows = await self._session.scalars(
            select(ArchitectureLockRow.arch_version).where(
                ArchitectureLockRow.mission_id == mission_id
            )
        )
        return max(rows.all(), default=0)

    async def _research_notes(self, mission_id: str) -> list[AuthorizedNoteSlice]:
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="architect-reader",
            task_id=f"architecture-read-{mission_id}",
        ) as access:
            package = await read_artifact(
                self._session, access, HubZone.ACCESS_CONTROL_DECISIONS, PACKAGE_PATH
            )
            decisions = await read_artifact(
                self._session, access, HubZone.ACCESS_CONTROL_DECISIONS, DECISIONS_PATH
            )
            summaries = await SummaryNoteService(self._session).get_summaries(mission_id)
        return [
            note_of(package),
            note_of(decisions),
            *(
                AuthorizedNoteSlice(note_id=s.note_id, path=s.branch_path, content=s.summary)
                for s in summaries
                if s.branch_path != SUMMARY_PATH
            ),
        ]

    async def _publish(self, record: ArchitectureLockRecord) -> None:
        path = f"{LOCK_PATH_PREFIX}{record.arch_version}.json"
        async with scoped_access(
            self._session,
            record.mission_id,
            role=AgentRole.MASTER,
            name="architect-lock",
            task_id=f"architecture-lock-{record.mission_id}-v{record.arch_version}",
        ) as access:
            await write_json(
                self._session,
                access,
                HubZone.ACCESS_CONTROL_DECISIONS,
                path,
                record,
                f"Architecture lock v{record.arch_version}",
            )
            await access.require(AccessAction.WRITE, HubZone.SUMMARY_NOTES, SUMMARY_PATH)
            await SummaryNoteService(self._session).upsert_summary(
                record.mission_id,
                SUMMARY_PATH,
                SummaryNoteWrite(
                    summary=clamp(
                        f"v{record.arch_version}: {record.spec.summary} "
                        f"[modules: {', '.join(record.spec.module_names())}]",
                        MAX_SUMMARY_CHARS,
                    ),
                    evidence_refs=[path],
                ),
                access.agent_id,
            )
            await log_completion(
                self._session,
                access,
                summary=f"Architecture v{record.arch_version} locked",
                outputs=[path],
                next_step="implementation planning",
            )
