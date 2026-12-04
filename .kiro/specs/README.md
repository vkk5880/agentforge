# AgentForge Specs

Nine specifications drive the build. Each folder holds `requirements.md` (EARS requirements and correctness properties), `design.md` and `tasks.md`.

| Folder | Name | Milestone |
| :--- | :--- | :---: |
| `01-mission-intelligence` | Mission Intelligence | M1 |
| `02-knowledge-and-access-hub` | Knowledge and Access Hub | M2 |
| `03-fresh-agent-runtime` | Fresh Agent Runtime | M1 |
| `04-issue-and-governance-engine` | Issue and Governance Engine | M2 |
| `05-research-intelligence` | Research Intelligence | M3 |
| `06-architecture-and-planning` | Architecture and Planning | M4 |
| `07-execution-intelligence` | Execution Intelligence | M4 |
| `08-integration-and-quality` | Integration, Guardian and Quality | M4/M5 |
| `09-agent-network-and-settings` | Agent Network and Settings | Live Kiro Crew |

## Milestone gates

M1 to M5 each end with `/scripts/verify_m1.py` .. `/scripts/verify_m5.py`. A milestone is complete only when targeted tests, `ruff check`, `mypy --strict` and (from M5) `tsc --noEmit` pass.

## Conventions

- EARS form: WHEN / IF ... THE SYSTEM SHALL ...
- Paths are repo-relative and start with `/`.
- Specs stay concise and contain no large code blocks.
