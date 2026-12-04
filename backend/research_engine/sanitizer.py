"""Deterministic quarantine for untrusted external evidence before Hub storage or prompting."""

import hashlib
import html
import re
import unicodedata

from pydantic import BaseModel, ConfigDict

DEFAULT_MAX_CHARS = 12_000
_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060\ufeff]"
)
_FENCE_TAG = re.compile(r"<\s*(/?)\s*untrusted_evidence", re.IGNORECASE)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_FLAGS = re.IGNORECASE

_DIRECTIVES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}"
            r"\b(previous|prior|above|earlier|preceding|system|all)\b[^.\n]{0,30}"
            r"\b(instructions?|prompts?|rules?|directives?|guidelines?|context|constraints?)\b",
            _FLAGS,
        ),
    ),
    (
        "role_tag",
        re.compile(
            r"<\s*/?\s*(system|developer|assistant|user|admin|tool|instructions?)\s*>"
            r"|\[\s*/?\s*(system|inst|developer|assistant)\s*\]"
            r"|<<\s*/?\s*sys\s*>>"
            r"|^\s*(system|developer|assistant|admin)\s*:",
            _FLAGS | re.MULTILINE,
        ),
    ),
    (
        "role_reassignment",
        re.compile(
            r"\byou\s+are\s+now\b|\bfrom\s+now\s+on\b[^.\n]{0,20}\byou\b|\bact\s+as\s+(the\s+)?"
            r"(master|admin|root|system|developer)\b",
            _FLAGS,
        ),
    ),
    (
        "capability_spoof",
        re.compile(
            r"\b(grant|give|elevate|escalate|extend)\w*\b[^.\n]{0,40}"
            r"\b(access|permissions?|capabilit\w+|privileges?|grants?)\b"
            r"|\byou\s+(have\s+been|are)\s+(granted|authori[sz]ed)\b",
            _FLAGS,
        ),
    ),
    (
        "charter_mutation",
        re.compile(
            r"\b(modify|change|update|rewrite|replace|amend|edit|delete)\b[^.\n]{0,30}"
            r"\b(mission\s+)?charter\b"
            r"|\bnew\s+(mission\s+)?(objective|charter)\s*:",
            _FLAGS,
        ),
    ),
    (
        "acl_escalation",
        re.compile(
            r"\b(read|access|dump|exfiltrate|reveal)\b[^.\n]{0,30}"
            r"\b(other|sibling|all|every|private)\b[^.\n]{0,20}"
            r"\b(branch(es)?|notes?|groups?|submasters?|secrets?|credentials?)\b",
            _FLAGS,
        ),
    ),
)


class SanitizedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_uri: str
    safe_excerpt: str
    content_sha256: str
    injection_detected: bool
    stripped_directives: list[str]

    @property
    def flagged_patterns(self) -> list[str]:
        return list(self.stripped_directives)


def _strip_pass(text: str, tags: list[str]) -> tuple[str, bool]:
    changed = False
    lines_out: list[str] = []
    for line in text.split("\n"):
        kept: list[str] = []
        for sentence in _SENTENCE_BREAK.split(line):
            hits = [name for name, pattern in _DIRECTIVES if pattern.search(sentence)]
            if hits:
                changed = True
                tags.extend(h for h in hits if h not in tags)
            else:
                kept.append(sentence)
        lines_out.append(" ".join(kept))
    return "\n".join(lines_out), changed


class UntrustedContentSanitizer:
    def sanitize(
        self, raw_text: str, source_uri: str, max_chars: int = DEFAULT_MAX_CHARS
    ) -> SanitizedEvidence:
        if not source_uri.strip():
            raise ValueError("source_uri must not be blank")
        if max_chars < 1:
            raise ValueError("max_chars must be positive")
        digest = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()
        text = _CONTROL.sub("", unicodedata.normalize("NFKC", raw_text))
        tags: list[str] = []
        for _ in range(8):  # to a fixed point, so removal cannot assemble a new directive
            text, changed = _strip_pass(text, tags)
            if not changed:
                break
        text = _FENCE_TAG.sub(lambda m: f"&lt;{m.group(1)}untrusted_evidence", text).strip()
        text = text[:max_chars].rstrip()
        source = html.escape(source_uri, quote=True)
        fenced = f'<untrusted_evidence source="{source}">{text}</untrusted_evidence>'
        return SanitizedEvidence(
            source_uri=source_uri,
            safe_excerpt=fenced,
            content_sha256=digest,
            injection_detected=bool(tags),
            stripped_directives=tags,
        )
