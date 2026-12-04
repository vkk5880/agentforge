"""Stateless mission controller: all state lives in the database."""

from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import (
    AgentExecutionResult,
    AgentTaskPacket,
    ClarificationAnswer,
    ClarificationQuestion,
    MissionCharter,
    MissionCreateRequest,
    MissionRecordResponse,
    MissionStage,
)
from backend.contracts.graph import map_run_status, run_node_id
from backend.db.models import (
    AgentRunAuditRow,
    ClarificationTurnRow,
    MissionCharterVersionRow,
    MissionRow,
)
from backend.mission_engine.clarification import (
    AnsweredTurn,
    CharterDraft,
    ClarificationCoordinator,
)
from backend.mission_engine.state_machine import (
    InvalidStageTransitionError,
    validate_stage_transition,
)


class AgentLauncherProtocol(Protocol):
    async def launch_fresh_agent(
        self, packet: AgentTaskPacket, output_model: type[BaseModel] | None = None
    ) -> AgentExecutionResult: ...


class MissionNotFoundError(LookupError):
    pass


class MissionController:
    """Holds only injected collaborators; no chat state and no mission caches."""

    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        max_clarification_rounds: int,
        coordinator: ClarificationCoordinator | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._max_rounds = max_clarification_rounds
        self._coordinator = coordinator or ClarificationCoordinator()

    # ----- public API -----

    async def create_mission(self, request: MissionCreateRequest) -> MissionRecordResponse:
        mission = MissionRow(
            mission_id=uuid4().hex,
            title=request.title,
            raw_request=request.raw_request,
            constraints_json=list(request.constraints),
            stage=MissionStage.DRAFT.value,
            clarification_round=0,
        )
        self._session.add(mission)
        await self._session.flush()
        await self._advance_clarification(mission, force_charter=False)
        await self._session.commit()
        return await self._record(mission)

    async def submit_clarification_answer(
        self, mission_id: str, answers: list[ClarificationAnswer]
    ) -> MissionRecordResponse:
        mission = await self._load(mission_id)
        stage = MissionStage(mission.stage)
        if stage is not MissionStage.CLARIFYING:
            raise InvalidStageTransitionError(stage, MissionStage.AWAITING_CHARTER_APPROVAL)
        pending = {
            t.question_id: t
            for t in await self._turns(mission_id)
            if t.answer is None and t.round_number == mission.clarification_round
        }
        for a in answers:
            if a.question_id not in pending:
                raise ValueError(f"unknown or already answered question: {a.question_id}")
        now = datetime.now(UTC)
        for a in answers:
            turn = pending[a.question_id]
            turn.answer, turn.answered_at = a.answer, now
        await self._session.flush()
        force = mission.clarification_round >= self._max_rounds
        await self._advance_clarification(mission, force_charter=force)
        await self._session.commit()
        return await self._record(mission)

    async def approve_charter(
        self, mission_id: str, approved_by: str, version: int | None = None
    ) -> MissionRecordResponse:
        mission = await self._load(mission_id)
        stage = MissionStage(mission.stage)
        validate_stage_transition(stage, MissionStage.CHARTER_APPROVED)
        row = await self._latest_charter_row(mission_id)
        if row is None:
            raise ValueError("mission has no charter to approve")
        if version is not None and version != row.version:
            raise ValueError(f"version {version} is not the latest charter version {row.version}")
        charter = self._charter(row)
        if charter.approved_at is not None:
            raise InvalidStageTransitionError(stage, MissionStage.CHARTER_APPROVED)
        approved = MissionCharter.model_validate(
            {
                **charter.model_dump(),
                "stage": MissionStage.CHARTER_APPROVED,
                "approved_at": datetime.now(UTC),
                "approved_by": approved_by,
            }
        )
        row.charter_json = approved.model_dump(mode="json")
        mission.stage = MissionStage.CHARTER_APPROVED.value
        await self._session.commit()
        return await self._record(mission)

    async def get_mission(self, mission_id: str) -> MissionRecordResponse:
        return await self._record(await self._load(mission_id))

    async def list_missions(self) -> list[MissionRecordResponse]:
        rows = (
            (await self._session.execute(select(MissionRow).order_by(MissionRow.created_at)))
            .scalars()
            .all()
        )
        return [await self._record(m) for m in rows]

    async def transition_stage(
        self, mission_id: str, target_stage: MissionStage
    ) -> MissionRecordResponse:
        mission = await self._load(mission_id)
        current = MissionStage(mission.stage)
        validate_stage_transition(current, target_stage)
        if target_stage is MissionStage.CHARTER_APPROVED:
            raise InvalidStageTransitionError(current, target_stage)  # use approve_charter
        if target_stage is MissionStage.AWAITING_CHARTER_APPROVAL:
            if current is not MissionStage.CHARTER_APPROVED:
                raise InvalidStageTransitionError(current, target_stage)
            row = await self._latest_charter_row(mission_id)
            if row is None:
                raise ValueError("mission has no charter to revise")
            previous = self._charter(row)
            revised = MissionCharter.model_validate(
                {
                    **previous.model_dump(),
                    "version": previous.version + 1,
                    "stage": MissionStage.AWAITING_CHARTER_APPROVAL,
                    "approved_at": None,
                    "approved_by": None,
                }
            )
            self._session.add(self._charter_row(revised))
        mission.stage = target_stage.value
        await self._session.commit()
        return await self._record(mission)

    # ----- clarification loop -----

    async def _advance_clarification(self, mission: MissionRow, *, force_charter: bool) -> None:
        constraints = [str(c) for c in mission.constraints_json]
        turns = await self._answered_turns(mission.mission_id)
        round_number = mission.clarification_round
        if not force_charter:
            packet = self._coordinator.build_clarifier_packet(
                mission_id=mission.mission_id,
                raw_request=mission.raw_request,
                constraints=constraints,
                turns=turns,
                round_number=round_number + 1,
            )
            result = await self._launch(packet)
            draft = self._coordinator.parse_clarifier(result)
            if draft.questions and not draft.ready_for_charter:
                mission.clarification_round = round_number + 1
                mission.stage = MissionStage.CLARIFYING.value
                for q in draft.questions:
                    self._session.add(self._question_row(mission.mission_id, round_number + 1, q))
                await self._session.flush()
                return
        master = self._coordinator.build_master_packet(
            mission_id=mission.mission_id,
            raw_request=mission.raw_request,
            constraints=constraints,
            turns=turns,
            round_number=round_number,
            force_assumptions=force_charter,
        )
        charter = self._coordinator.parse_charter(await self._launch(master))
        mission.stage = MissionStage.AWAITING_CHARTER_APPROVAL.value
        self._session.add(self._charter_row(self._build_charter(mission, charter)))
        await self._session.flush()

    async def _launch(self, packet: AgentTaskPacket) -> AgentExecutionResult:
        result = await self._launcher.launch_fresh_agent(packet)
        audit = AgentRunAuditRow(
            run_id=result.run_id,
            packet_id=result.packet_id,
            mission_id=result.mission_id,
            task_id=result.task_id,
            agent_role=result.agent_role,
            session_id=result.run_id,
            status=result.status.value,
            summary=result.summary,
            spawn_flags_json=result.spawn_flags.model_dump(),
            session_terminated=result.session_terminated,
        )
        self._session.add(audit)
        await self._session.flush()
        # imported here because the monitoring package imports this module at load time
        from backend.monitoring.events import publish_session_event

        await publish_session_event(
            self._session,
            result.mission_id,
            "graph.node_updated",
            {
                "id": run_node_id(audit.run_id),
                "kind": "run",
                "role": audit.agent_role,
                "status": map_run_status(audit.status),
                "task_id": audit.task_id,
            },
        )
        return result

    # ----- persistence helpers -----

    async def _load(self, mission_id: str) -> MissionRow:
        mission = await self._session.get(MissionRow, mission_id)
        if mission is None:
            raise MissionNotFoundError(mission_id)
        return mission

    async def _turns(self, mission_id: str) -> list[ClarificationTurnRow]:
        stmt = (
            select(ClarificationTurnRow)
            .where(ClarificationTurnRow.mission_id == mission_id)
            .order_by(ClarificationTurnRow.id)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def _answered_turns(self, mission_id: str) -> list[AnsweredTurn]:
        return [
            AnsweredTurn(round_number=t.round_number, question=t.question, answer=t.answer)
            for t in await self._turns(mission_id)
        ]

    async def _latest_charter_row(self, mission_id: str) -> MissionCharterVersionRow | None:
        stmt = (
            select(MissionCharterVersionRow)
            .where(MissionCharterVersionRow.mission_id == mission_id)
            .order_by(MissionCharterVersionRow.version.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    def _question_row(
        mission_id: str, round_number: int, q: ClarificationQuestion
    ) -> ClarificationTurnRow:
        return ClarificationTurnRow(
            mission_id=mission_id,
            round_number=round_number,
            question_id=q.question_id,
            question=q.question,
            rationale=q.rationale,
        )

    @staticmethod
    def _charter(row: MissionCharterVersionRow) -> MissionCharter:
        return MissionCharter.model_validate(row.charter_json, strict=False)

    @staticmethod
    def _charter_row(charter: MissionCharter) -> MissionCharterVersionRow:
        return MissionCharterVersionRow(
            mission_id=charter.mission_id,
            version=charter.version,
            charter_json=charter.model_dump(mode="json"),
        )

    @staticmethod
    def _build_charter(mission: MissionRow, draft: CharterDraft) -> MissionCharter:
        constraints: list[str] = []
        for c in [*map(str, mission.constraints_json), *draft.constraints]:
            if c not in constraints:
                constraints.append(c)
        constraints.extend(f"Assumption: {a}" for a in draft.assumptions)
        return MissionCharter(
            mission_id=mission.mission_id,
            version=1,
            title=mission.title,
            raw_request=mission.raw_request,
            objective=draft.objective,
            requirements=draft.requirements,
            constraints=constraints,
            acceptance_criteria=draft.acceptance_criteria,
            stage=MissionStage.AWAITING_CHARTER_APPROVAL,
        )

    async def _record(self, mission: MissionRow) -> MissionRecordResponse:
        await self._session.refresh(mission)
        row = await self._latest_charter_row(mission.mission_id)
        stage = MissionStage(mission.stage)
        pending = (
            [
                ClarificationQuestion(
                    question_id=t.question_id, question=t.question, rationale=t.rationale
                )
                for t in await self._turns(mission.mission_id)
                if t.answer is None and t.round_number == mission.clarification_round
            ]
            if stage is MissionStage.CLARIFYING
            else []
        )
        return MissionRecordResponse(
            mission_id=mission.mission_id,
            title=mission.title,
            raw_request=mission.raw_request,
            constraints=[str(c) for c in mission.constraints_json],
            stage=stage,
            clarification_round=mission.clarification_round,
            pending_questions=pending,
            charter=self._charter(row) if row is not None else None,
            created_at=mission.created_at,
            updated_at=mission.updated_at,
        )
