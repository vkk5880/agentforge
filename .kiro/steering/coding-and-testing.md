---
inclusion: always
---

# Coding and Testing Standards

## Hygiene
- Zero mocks or stubs in production folders: never put mock data, fixtures, dummy fallbacks or bypass flags in `/backend/`, `/ui/src/`, `/mcp_server/` or `/agents/`. All fixtures, recordings and stubs live in `/tests/` (`fixtures/`, `unit/`, `integration/`, `baseline/`).
- Exact pins: `==` only in `/requirements.txt` and `/pyproject.toml`. No `^`, `~` or `@latest` in `/ui/package.json`.
- Paths in specs and docs are repo-relative and start with `/` (for example `/backend/`). Never use `file:///` URIs or home-directory paths.
- Keep specs concise and algorithmic. No 50 to 200 line code dumps in `.kiro/specs/`.
- Work only on the active spec and task slice. No speculative helpers, extra abstraction layers or unneeded libraries.
- API integration tests use `/tests/fixtures/network_app.py`: the real app and launcher over the gateway emulation in `/tests/fixtures/fake_kiro_crew.py`. Graph tests create rows only through the real endpoints and services.

## TDD workflow
1. Red: write a failing test first.
2. Green: implement the smallest clean production change.
3. Verify with fresh runs of targeted `pytest`, `ruff check`, `mypy --strict`, and `tsc --noEmit` (plus UI tests) for touched and affected files.
4. Run `/scripts/verify_mN.py` at each milestone gate before advancing.
5. Update the milestone `OUTPUTS.md` registry when public contracts change.

## Verification before completion
Do not mark work complete until build, lint, type checks and targeted tests pass in a fresh run. Do not run benchmarks.

## Commits
Small conventional commits (`feat(...)`, `test(...)`, `chore(...)`, `docs(...)`) per verified slice. Never commit `.env` or runtime files in `/data/`.
