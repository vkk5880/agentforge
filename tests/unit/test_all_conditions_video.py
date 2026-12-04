import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_SPEC = importlib.util.spec_from_file_location(
    "all_conditions_video", _SCRIPTS / "all_conditions_video.py"
)
assert _SPEC is not None and _SPEC.loader is not None
acv: ModuleType = importlib.util.module_from_spec(_SPEC)
sys.modules["all_conditions_video"] = acv
_SPEC.loader.exec_module(acv)

e2e_videos = acv.e2e_videos


def _entry(
    title: str, status: str = "passed", video: str | None = "a.webm", walk: bool = False
) -> object:
    return e2e_videos.TestEntry(
        title=title,
        file="99-x.spec.ts" if walk else "01-x.spec.ts",
        description=f"{title} works",
        status=status,
        duration_ms=1000,
        video=Path(video) if video else None,
        is_walkthrough=walk,
    )


def test_select_segments_orders_and_skips() -> None:
    entries = [
        _entry("a"),
        _entry("failed", status="failed"),
        _entry("novideo", video=None),
        _entry("skip", status="skipped"),
        _entry("b"),
        _entry("walk", walk=True),
    ]
    assert [s.title for s in acv.select_segments(entries)] == ["walk", "a", "b"]


def test_concat_list_escapes_quotes() -> None:
    text = acv.concat_list([Path("/t/a.mp4"), Path("/t/it's.mp4")])
    assert text == "file '/t/a.mp4'\nfile '/t/it'\\''s.mp4'\n"


def test_timestamps_and_notes() -> None:
    starts = acv.timestamps([10.0, 30.0], card_seconds=2.0)
    assert starts == [0.0, 12.0]
    segments = acv.select_segments([_entry("a"), _entry("b")])
    notes = acv.render_notes(segments, starts, "abc")
    assert "| 0:00 | a: a works |" in notes
    assert "| 0:12 | b: b works |" in notes
    assert acv.format_time(125.9) == "2:05"
