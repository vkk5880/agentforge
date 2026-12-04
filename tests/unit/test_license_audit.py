import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_verify_m5() -> object:
    spec = importlib.util.spec_from_file_location("verify_m5", ROOT / "scripts" / "verify_m5.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_repository_license_is_mit_and_audit_accepts_it() -> None:
    module = _load_verify_m5()
    assert module._c03(False) is None  # type: ignore[attr-defined]
    assert "MIT License" in (ROOT / "LICENSE").read_text(encoding="utf-8")


def test_audit_rejects_a_non_mit_license(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = _load_verify_m5()
    (tmp_path / "LICENSE").write_text("BSD 3-Clause License\n", encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    assert module._c03(False) == "not MIT"  # type: ignore[attr-defined]
