"""Kiro Crew backend entry point: ``python -m backend.serve``.

Kiro Crew starts the app backend with ``PORT`` set and requires it to listen on 127.0.0.1. The
health route ``/api/v1/health`` answers an unsigned GET with a 2xx.
"""

import os

import uvicorn

from backend.main import create_app

HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def resolve_port(environ: dict[str, str] | None = None) -> int:
    raw = (environ if environ is not None else dict(os.environ)).get("PORT", "")
    if not raw:
        return DEFAULT_PORT
    port = int(raw)
    if not 0 < port < 65536:
        raise ValueError(f"PORT out of range: {port}")
    return port


def main() -> None:
    uvicorn.run(create_app(), host=HOST, port=resolve_port(), log_level="info")


if __name__ == "__main__":
    main()
