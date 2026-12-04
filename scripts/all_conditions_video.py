"""Build all-conditions.mp4: every passing test video behind a title card.

Reads the Playwright JSON report and the raw webm recordings (not the downscaled docs
mp4s), so the result keeps the recorded quality. The full walkthrough comes first, then
the per-test videos in spec order. Failed, skipped and video-less tests are left out.
Also writes release notes listing each condition with its start timestamp.

    python scripts/all_conditions_video.py --out release
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any


def _load_sibling(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


e2e_videos = _load_sibling("e2e_videos")
TestEntry = e2e_videos.TestEntry
classify = e2e_videos.classify
parse_results = e2e_videos.parse_results

OUTPUT_NAME = "all-conditions.mp4"
NOTES_NAME = "release-notes.md"
CARD_SECONDS = 2.0
WIDTH, HEIGHT, FPS = 1920, 1080, 30
ENCODE = [
    "-c:v", "libx264", "-crf", "18", "-preset", "slow", "-pix_fmt", "yuv420p",
    "-r", str(FPS), "-an",
]  # fmt: skip


@dataclass
class Segment:
    title: str
    description: str
    video: Path


def select_segments(entries: list[Any]) -> list[Segment]:
    """Walkthrough first, then the other passing visual tests in spec order."""
    published = [e for e in entries if classify(e) == "published" and e.video is not None]
    ordered = [e for e in published if e.is_walkthrough] + [
        e for e in published if not e.is_walkthrough
    ]
    return [Segment(e.title, e.description, e.video) for e in ordered if e.video is not None]


def concat_list(paths: list[Path]) -> str:
    """Text for ffmpeg's concat demuxer; single quotes are escaped."""
    lines = []
    for path in paths:
        escaped = str(path).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    return "\n".join(lines) + "\n"


def timestamps(clip_seconds: list[float], card_seconds: float = CARD_SECONDS) -> list[float]:
    """Start time of each title card when every clip is preceded by one card."""
    starts: list[float] = []
    now = 0.0
    for clip in clip_seconds:
        starts.append(now)
        now += card_seconds + clip
    return starts


def format_time(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_notes(segments: list[Segment], starts: list[float], sha: str) -> str:
    lines = [
        "Every working condition covered by the Playwright suite, in one video "
        f"({WIDTH}x{HEIGHT}). Built from commit `{sha}`.",
        "",
        "| Time | Condition |",
        "| --- | --- |",
    ]
    for segment, start in zip(segments, starts, strict=True):
        text = _cell(segment.title)
        if segment.description:
            text += ": " + _cell(segment.description)
        lines.append(f"| {format_time(start)} | {text} |")
    lines += ["", "`full-walkthrough.mp4` is the same walkthrough as a standalone file.", ""]
    return "\n".join(lines)


def _run(command: list[str]) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def probe_seconds(path: Path) -> float:
    out = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path),
    ])  # fmt: skip
    return float(out.strip())


def _scale_filter() -> str:
    return (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={FPS}"
    )


def make_card(segment: Segment, work: Path, index: int) -> Path:
    title_file = work / f"title-{index}.txt"
    sub_file = work / f"sub-{index}.txt"
    title_file.write_text("\n".join(textwrap.wrap(segment.title, 50)), encoding="utf-8")
    sub_file.write_text("\n".join(textwrap.wrap(segment.description, 80)), encoding="utf-8")
    target = work / f"card-{index}.mp4"
    draw = (
        f"drawtext=textfile={title_file}:fontcolor=white:fontsize=56:x=(w-text_w)/2:y=(h/2)-120,"
        f"drawtext=textfile={sub_file}:fontcolor=0xbbbbbb:fontsize=36:x=(w-text_w)/2:y=(h/2)+40"
    )
    _run([
        "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
        "-i", f"color=c=0x111827:s={WIDTH}x{HEIGHT}:r={FPS}:d={CARD_SECONDS}",
        "-vf", draw, *ENCODE, str(target),
    ])  # fmt: skip
    return target


def make_clip(segment: Segment, work: Path, index: int) -> Path:
    target = work / f"clip-{index}.mp4"
    _run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(segment.video),
        "-vf", _scale_filter(), *ENCODE, str(target),
    ])  # fmt: skip
    return target


def build(segments: list[Segment], out_dir: Path, sha: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        parts: list[Path] = []
        clip_seconds: list[float] = []
        for index, segment in enumerate(segments):
            parts.append(make_card(segment, work, index))
            clip = make_clip(segment, work, index)
            parts.append(clip)
            clip_seconds.append(probe_seconds(clip))
        list_file = work / "concat.txt"
        list_file.write_text(concat_list(parts), encoding="utf-8")
        _run([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
            "-i", str(list_file), "-c", "copy", "-movflags", "+faststart",
            str(out_dir / OUTPUT_NAME),
        ])  # fmt: skip
    notes = render_notes(segments, timestamps(clip_seconds), sha)
    (out_dir / NOTES_NAME).write_text(notes, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", default="tests/e2e/test-results/results.json")
    parser.add_argument("--out", default="release")
    parser.add_argument("--sha", default="unknown")
    args = parser.parse_args(argv)

    results_path = Path(args.results)
    if not results_path.is_file():
        print(f"results file not found: {results_path}", file=sys.stderr)
        return 1
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("ffmpeg and ffprobe are required", file=sys.stderr)
        return 1
    report = json.loads(results_path.read_text(encoding="utf-8"))
    segments = select_segments(parse_results(report, results_path.parent))
    if not segments:
        print("no passing videos to join", file=sys.stderr)
        return 1
    build(segments, Path(args.out), args.sha)
    print(f"wrote {Path(args.out) / OUTPUT_NAME} ({len(segments)} conditions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
