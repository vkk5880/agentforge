"""Deterministic test-only launcher that records every packet it receives."""

from itertools import count
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from backend.contracts import AgentExecutionResult, AgentRunStatus, AgentTaskPacket, SpawnRunFlags


class FakeFreshLauncher:
    def __init__(self, question_rounds: list[list[str]] | None = None) -> None:
        # one entry per clarifier call; each entry is the list of question texts to ask
        self._rounds = list(question_rounds if question_rounds is not None else [["Which stack?"]])
        self.packets: list[AgentTaskPacket] = []
        self._ids = count(1)

    async def launch_fresh_agent(
        self, packet: AgentTaskPacket, output_model: type[BaseModel] | None = None
    ) -> AgentExecutionResult:
        self.packets.append(packet)
        n = next(self._ids)
        output: dict[str, Any]
        if packet.agent_role == "clarifier":
            texts = self._rounds.pop(0) if self._rounds else []
            output = {
                "questions": [
                    {"question_id": f"q{n}-{i}", "question": t, "rationale": "needed"}
                    for i, t in enumerate(texts)
                ],
                "ready_for_charter": not texts,
            }
        else:
            output = {
                "objective": "Deliver the requested system",
                "requirements": ["Catalog", "Checkout"],
                "constraints": ["Use Python"],
                "acceptance_criteria": ["Checkout completes"],
                "assumptions": ["Single currency"],
            }
        return AgentExecutionResult(
            run_id=f"run-{uuid4().hex}",
            packet_id=packet.packet_id,
            mission_id=packet.mission_id,
            task_id=packet.task_id,
            agent_role=packet.agent_role,
            status=AgentRunStatus.COMPLETED,
            summary="ok",
            structured_output=output,
            artifacts_written=[],
            outstanding_items=[],
            spawn_flags=SpawnRunFlags(),
            session_terminated=True,
        )
