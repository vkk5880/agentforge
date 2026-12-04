"""Test helper: the effective role policy for one agent, read through the real loader."""

from pathlib import Path
from typing import Any

from backend.agent_runtime import load_role_manifest


def manifest_view(agents_dir: Path, role: str) -> dict[str, Any]:
    """Return the agent prompt joined with the backend-owned policy, as plain data."""
    manifest = load_role_manifest(agents_dir, role)
    return {
        "role": manifest.role,
        "displayName": manifest.display_name,
        "executionMode": manifest.execution_mode,
        "systemInstructions": manifest.system_instructions,
        "contextPolicy": manifest.context_policy.model_dump(),
        "allowSessionContinuation": manifest.allow_session_continuation,
    }
