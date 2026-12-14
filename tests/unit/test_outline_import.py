from pathlib import Path
import runpy

import pytest
import requests

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def isolated_import(tmp_path, monkeypatch):
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda: False)
    monkeypatch.delenv("OUTLINE_TOKEN", raising=False)
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "catalog.db"))

    def blocked(*args, **kwargs):
        raise AssertionError("Outline request must not be made")

    monkeypatch.setattr(requests.Session, "request", blocked)
    return tmp_path


def test_importing_outline_module_does_not_run_sync(isolated_import):
    runpy.run_path(str(ROOT / "import_outline.py"), run_name="import_outline_test")
    assert list(isolated_import.iterdir()) == []


def test_outline_import_requires_explicit_token_before_side_effects(isolated_import):
    with pytest.raises(RuntimeError, match="OUTLINE_TOKEN"):
        runpy.run_path(str(ROOT / "import_outline.py"), run_name="__main__")
    assert list(isolated_import.iterdir()) == []
