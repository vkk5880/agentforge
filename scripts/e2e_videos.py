"""Convert Playwright e2e videos to mp4 and write the docs/videos index.

Reads the Playwright JSON report (suites -> specs -> tests -> results -> attachments),
converts each passed test's ``video`` attachment (webm) with ffmpeg and writes
``docs/videos/README.md``. Standard library only.

    python scripts/e2e_videos.py --sha "$GITHUB_SHA"
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

WALKTHROUGH_PREFIX = "99-"
WALKTHROUGH_NAME = "full-walkthrough.mp4"
FAILED_STATUSES = {"failed", "timedOut", "interrupted"}

Converter = Callable[[Path, Path], None]


@dataclass
class TestEntry:
    """One Playwright test with the data needed for the index."""

    title: str
    file: str
    description: str
    status: str
    duration_ms: int
    video: Path | None
    is_walkthrough: bool = False
    output_name: str | None = None
    size_bytes: int | None = None


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60].strip("-") or "test"


def _walk(
    suite: dict[str, Any], parents: list[str], depth: int
) -> list[tuple[list[str], dict[str, Any], dict[str, Any]]]:
    found: list[tuple[list[str], dict[str, Any], dict[str, Any]]] = []
    # Depth 0 is the report root and depth 1 a file; neither is a describe block.
    titles = parents if depth < 2 else [*parents, str(suite.get("title", ""))]
    for spec in suite.get("specs", []):
        for test in spec.get("tests", []):
            found.append((titles, spec, test))
    for child in suite.get("suites", []):
        found.extend(_walk(child, titles, depth + 1))
    return found


def _pick_video(result: dict[str, Any], base_dir: Path) -> Path | None:
    for attachment in result.get("attachments", []):
        if attachment.get("name") != "video":
            continue
        raw = attachment.get("path")
        if not raw:
            continue
        path = Path(raw)
        return path if path.is_absolute() else base_dir / path
    return None


def parse_results(report: dict[str, Any], base_dir: Path) -> list[TestEntry]:
    """Flatten a Playwright JSON report into ordered test entries."""
    entries: list[TestEntry] = []
    root: dict[str, Any] = {"suites": report.get("suites", []), "specs": []}
    for titles, spec, test in _walk(root, [], 0):
        results = test.get("results", [])
        last = results[-1] if results else {}
        status = str(last.get("status", test.get("status", "unknown")))
        description = ""
        for annotation in test.get("annotations", []):
            if annotation.get("type") == "description":
                description = str(annotation.get("description", ""))
        title = " > ".join([*[t for t in titles if t], str(spec.get("title", ""))])
        file = str(spec.get("file", ""))
        entries.append(
            TestEntry(
                title=title,
                file=file,
                description=description,
                status=status,
                duration_ms=int(last.get("duration", 0)),
                video=_pick_video(last, base_dir),
                is_walkthrough=Path(file).name.startswith(WALKTHROUGH_PREFIX),
            )
        )
    return entries


def ffmpeg_convert(source: Path, target: Path) -> None:
    """Convert a webm recording to a small mp4."""
    command = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(source),
        "-vf", "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264", "-crf", "30", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an", str(target),
    ]  # fmt: skip
    subprocess.run(command, check=True)


def classify(entry: TestEntry) -> str:
    """Return published, failed, no-video or missing-video."""
    if entry.status in FAILED_STATUSES:
        return "failed"
    if entry.status == "skipped":
        return "skipped"
    if entry.video is None:
        return "no-video"
    return "published"


def build_index(
    entries: list[TestEntry], out_dir: Path, sha: str, convert: Converter = ffmpeg_convert
) -> str:
    """Convert videos into out_dir and return the README.md text."""
    out_dir.mkdir(parents=True, exist_ok=True)
    counter = 0
    for entry in entries:
        counter += 1
        if classify(entry) != "published" or entry.video is None:
            continue
        name = (
            WALKTHROUGH_NAME
            if entry.is_walkthrough
            else f"{counter:02d}-{slugify(entry.title)}.mp4"
        )
        target = out_dir / name
        convert(entry.video, target)
        entry.output_name = name
        entry.size_bytes = target.stat().st_size if target.exists() else 0
    return render_index(entries, sha)


def _duration(ms: int) -> str:
    seconds = round(ms / 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _size(size: int | None) -> str:
    if size is None:
        return "-"
    return f"{size / 1024 / 1024:.2f} MB"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_index(entries: list[TestEntry], sha: str) -> str:
    lines = ["# Demo videos", ""]
    walkthrough = next((e for e in entries if e.output_name == WALKTHROUGH_NAME), None)
    if walkthrough is not None:
        lines += [
            "## Full walkthrough",
            "",
            f"[{WALKTHROUGH_NAME}]({WALKTHROUGH_NAME}) "
            f"({_duration(walkthrough.duration_ms)}, {_size(walkthrough.size_bytes)}). "
            f"{walkthrough.description}".rstrip(),
            "",
        ]
    lines += [
        "## Per-test videos",
        "",
        "| Test | Working condition shown | Duration | Size | Status | Video |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        kind = classify(entry)
        if entry.output_name:
            status, link = "passed", f"[{entry.output_name}]({entry.output_name})"
        elif kind == "no-video":
            status, link = "passed (non-visual, no video)", "-"
        elif kind == "skipped":
            status, link = "skipped", "-"
        else:
            status, link = "failed (not published)", "-"
        lines.append(
            f"| {_cell(entry.title)} | {_cell(entry.description) or '-'} | "
            f"{_duration(entry.duration_ms)} | {_size(entry.size_bytes)} | {status} | {link} |"
        )
    lines += [
        "",
        "All conditions in one 1920x1080 video, with a title card before each: "
        "[all-conditions.mp4 on the demo-videos release]"
        "(https://github.com/vkk5880/agentforge/releases/tag/demo-videos).",
        "",
        f"Generated by `scripts/e2e_videos.py` from the e2e-videos workflow at commit `{sha}`.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", default="tests/e2e/test-results/results.json")
    parser.add_argument("--out", default="docs/videos")
    parser.add_argument("--sha", required=True)
    args = parser.parse_args(argv)

    results_path = Path(args.results)
    if not results_path.is_file():
        print(f"results file not found: {results_path}", file=sys.stderr)
        return 1
    if shutil.which("ffmpeg") is None:
        print("ffmpeg is not installed", file=sys.stderr)
        return 1
    report = json.loads(results_path.read_text(encoding="utf-8"))
    entries = parse_results(report, results_path.parent)
    out_dir = Path(args.out)
    index = build_index(entries, out_dir, args.sha)
    (out_dir / "README.md").write_text(index, encoding="utf-8")
    failed = [e.title for e in entries if classify(e) == "failed"]
    print(f"wrote {out_dir / 'README.md'} ({len(entries)} tests, {len(failed)} failed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
