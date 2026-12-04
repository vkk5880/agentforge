"""Schema and write-scope validation of worker output before anything is persisted."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agent_runtime.context_firewall import find_forbidden_key
from backend.contracts import AgentExecutionResult, AgentRunStatus, AgentTaskPacket, SpawnRunFlags


class OutputValidationError(Exception):
    pass


_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _normalize(path: str) -> PurePosixPath:
    if not isinstance(path, str) or not path.strip() or path.startswith("/"):
        raise OutputValidationError(f"invalid artifact path: {path!r}")
    p = PurePosixPath(path)
    if ".." in p.parts or not p.parts:
        raise OutputValidationError(f"invalid artifact path: {path!r}")
    return p


def _in_scope(path: PurePosixPath, scopes: list[str]) -> bool:
    for scope in scopes:
        parts = PurePosixPath(scope).parts
        if path.parts[: len(parts)] == parts:
            return True
    return False


class OutputValidator:
    def validate_result(
        self,
        packet: AgentTaskPacket,
        raw_output: dict[str, Any],
        *,
        run_id: str,
        spawn_flags: SpawnRunFlags,
        session_terminated: bool,
        output_model: type[BaseModel] | None = None,
        credits: Decimal | None = None,
    ) -> AgentExecutionResult:
        if session_terminated is not True:
            raise OutputValidationError("worker session was not terminated")
        if not isinstance(spawn_flags, SpawnRunFlags):
            raise OutputValidationError("spawn flags must be SpawnRunFlags")
        if not isinstance(raw_output, dict):
            raise OutputValidationError("worker output must be a JSON object")
        bad = find_forbidden_key(raw_output, "output")
        if bad:
            raise OutputValidationError(f"forbidden conversational key at {bad}")

        summary = raw_output.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise OutputValidationError("summary must be a non-empty string")
        structured = raw_output.get("structured_output")
        if not isinstance(structured, dict):
            raise OutputValidationError("structured_output must be an object")
        self._check_schema(packet.expected_output_schema, structured)
        if output_model is not None:
            try:
                output_model.model_validate(structured)
            except ValidationError as exc:
                raise OutputValidationError(f"structured_output rejected by model: {exc}") from exc

        artifacts = raw_output.get("artifacts_written", [])
        if not isinstance(artifacts, list):
            raise OutputValidationError("artifacts_written must be a list")
        for item in artifacts:
            if not _in_scope(_normalize(item), packet.allowed_write_scopes):
                raise OutputValidationError(f"artifact outside allowed write scopes: {item!r}")

        try:
            return AgentExecutionResult(
                run_id=run_id,
                packet_id=packet.packet_id,
                mission_id=packet.mission_id,
                task_id=packet.task_id,
                agent_role=packet.agent_role,
                status=AgentRunStatus(raw_output.get("status", AgentRunStatus.COMPLETED.value)),
                summary=summary,
                structured_output=structured,
                artifacts_written=list(artifacts),
                outstanding_items=raw_output.get("outstanding_items", []),
                spawn_flags=spawn_flags,
                session_terminated=True,
                credits=credits,
            )
        except (ValidationError, ValueError) as exc:
            raise OutputValidationError(f"result rejected: {exc}") from exc

    @staticmethod
    def _check_schema(schema: dict[str, Any], structured: dict[str, Any]) -> None:
        for key, type_name in schema.items():
            check = _TYPE_CHECKS.get(str(type_name))
            if check is None:
                raise OutputValidationError(f"unknown schema type {type_name!r} for {key!r}")
            if key not in structured:
                raise OutputValidationError(f"missing required output field: {key}")
            if not check(structured[key]):
                raise OutputValidationError(f"output field {key!r} is not of type {type_name}")
