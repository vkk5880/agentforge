import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_SPEC = importlib.util.spec_from_file_location(
    "e2e_videos", Path(__file__).resolve().parents[2] / "scripts" / "e2e_videos.py"
)
assert _SPEC is not None and _SPEC.loader is not None
e2e_videos: ModuleType = importlib.util.module_from_spec(_SPEC)
sys.modules["e2e_videos"] = e2e_videos
_SPEC.loader.exec_module(e2e_videos)


def _test(status: str, video: str | None, description: str = "") -> dict[str, object]:
    attachments = [{"name": "video", "path": video, "contentType": "video/webm"}] if video else []
    return {
        "annotations": [{"type": "description", "description": description}],
        "results": [{"status": status, "duration": 65000, "attachments": attachments}],
    }


def _report(tmp_path: Path) -> dict[str, object]:
    ok = tmp_path / "ok.webm"
    ok.write_bytes(b"x")
    walk = tmp_path / "walk.webm"
    walk.write_bytes(b"y")
    bad = tmp_path / "bad.webm"
    bad.write_bytes(b"z")
    return {
        "suites": [
            {
                "title": "01-navigation.spec.ts",
                "specs": [],
                "suites": [
                    {
                        "title": "Navigation",
                        "specs": [
                            {
                                "title": "renders all views",
                                "file": "specs/01-navigation.spec.ts",
                                "tests": [_test("passed", str(ok), "Seven views render")],
                            },
                            {
                                "title": "broken | case",
                                "file": "specs/01-navigation.spec.ts",
                                "tests": [_test("failed", str(bad), "Never shown")],
                            },
                        ],
                    }
                ],
            },
            {
                "title": "10-mcp-smoke.spec.ts",
                "specs": [
                    {
                        "title": "mcp stdio",
                        "file": "specs/10-mcp-smoke.spec.ts",
                        "tests": [_test("passed", None, "MCP tools respond")],
                    }
                ],
            },
            {
                "title": "99-full-walkthrough.spec.ts",
                "specs": [
                    {
                        "title": "walkthrough",
                        "file": "specs/99-full-walkthrough.spec.ts",
                        "tests": [_test("passed", str(walk), "Every view in order")],
                    }
                ],
            },
        ]
    }


def test_build_index_with_injected_converter(tmp_path: Path) -> None:
    calls: list[tuple[Path, Path]] = []

    def fake_convert(source: Path, target: Path) -> None:
        calls.append((source, target))
        target.write_bytes(b"mp4" * 100)

    entries = e2e_videos.parse_results(_report(tmp_path), tmp_path)
    out = tmp_path / "videos"
    text = e2e_videos.build_index(entries, out, "abc1234", fake_convert)

    assert [t.name for _, t in calls] == [
        "01-navigation-renders-all-views.mp4",
        "full-walkthrough.mp4",
    ]
    assert (out / "full-walkthrough.mp4").exists()
    assert not (out / "02-navigation-broken-case.mp4").exists()
    assert text.index("## Full walkthrough") < text.index("## Per-test videos")
    assert "Seven views render" in text
    assert "failed (not published)" in text
    assert "passed (non-visual, no video)" in text
    assert "broken \\| case" in text
    assert "`abc1234`" in text
    assert "Navigation > renders all views" in text
