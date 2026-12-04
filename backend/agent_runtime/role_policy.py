"""Backend-owned execution policy for every AgentForge role.

Kiro Crew agent files hold only name, model, description, prompt and tools. The isolation
policy lives here instead: every role is a one-shot fresh agent, all four context flags are
false and session continuation is never allowed. The launcher refuses any role missing here.
"""

from typing import Final, Literal

from backend.contracts import SpawnRunFlags

ROLES: Final[tuple[str, ...]] = (
    "ai-scheduler",
    "architect",
    "challenger",
    "clarifier",
    "final-verifier",
    "group-handler",
    "implementation-planner",
    "implementer",
    "integration-qa",
    "master",
    "mission-guardian",
    "permission-agent",
    "qa-agent",
    "research-fixer",
    "research-integrator",
    "research-splitter",
    "research-verifier",
    "researcher",
    "security-agent",
    "split-verifier",
    "task-splitter",
    "verifier",
)

EXECUTION_MODE: Final[Literal["one_shot_fresh"]] = "one_shot_fresh"
ALLOW_SESSION_CONTINUATION: Final[Literal[False]] = False


def context_policy() -> SpawnRunFlags:
    """Return the all-false context policy shared by every role."""
    return SpawnRunFlags()
