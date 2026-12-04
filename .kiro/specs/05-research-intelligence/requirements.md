# Requirements: Research Intelligence

Milestone: M3. Broad research, independent verification, recursive splitting, challenger loops and integration.

## EARS requirements

1. WHEN a charter is locked, THE SYSTEM SHALL run a fresh broad Researcher and an independent Research Verifier.
2. WHEN retrieved documents are stored, THE SYSTEM SHALL sanitize and frame them as untrusted data.
3. WHEN a research scope is too large, THE SYSTEM SHALL split it recursively, with each split checked by a Split Verifier and corrected by a Split Fixer.
4. IF the split depth or step budget ceiling is reached, THE SYSTEM SHALL stop splitting and raise an issue.
5. WHEN a research point is produced, THE SYSTEM SHALL challenge it with a Point Challenger and fix it in a bounded loop before integration.

## Correctness properties

- Independence: verifier and challenger never share a session with the producer.
- Bounded recursion: split depth and loop count never exceed configured limits.
- Coverage: the union of verified splits covers the parent scope.
- Untrusted framing: embedded instructions in documents are never executed.
