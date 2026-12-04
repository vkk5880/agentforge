"""Test-only launcher: runs a scripted handler through the real OutputValidator."""

import inspect
import re
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from backend.agent_runtime import OutputValidator
from backend.contracts import AgentExecutionResult, AgentTaskPacket, SpawnRunFlags

Handler = Callable[[AgentTaskPacket], dict[str, Any] | Awaitable[dict[str, Any]]]
_MODE = re.compile(r"\[mode:([a-z0-9-]+)\]")


def mode_of(packet: AgentTaskPacket) -> str:
    match = _MODE.search(packet.objective)
    return match.group(1) if match else ""


class ScriptedLauncher:
    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self._validator = OutputValidator()
        self.packets: list[AgentTaskPacket] = []
        self.run_ids: list[str] = []

    def modes(self) -> list[str]:
        return [mode_of(p) for p in self.packets]

    def packets_for(self, mode: str) -> list[AgentTaskPacket]:
        return [p for p in self.packets if mode_of(p) == mode]

    async def launch_fresh_agent(
        self, packet: AgentTaskPacket, output_model: type[BaseModel] | None = None
    ) -> AgentExecutionResult:
        self.packets.append(packet)
        out = self._handler(packet)
        if inspect.isawaitable(out):
            out = await out
        run_id = f"run-{uuid4().hex}"
        self.run_ids.append(run_id)
        return self._validator.validate_result(
            packet,
            {"summary": "done", "structured_output": out},
            run_id=run_id,
            spawn_flags=SpawnRunFlags(),
            session_terminated=True,
            output_model=output_model,
        )
