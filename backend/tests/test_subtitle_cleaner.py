from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.api import router as routes
from app.core.errors import ConflictError
from app.main import app
from app.services import system


URL = "http://127.0.0.1:8765"
ENDPOINT = "/api/v1/system/subtitle-cleaner"
HEADERS = {"Origin": URL, "X-Video2Doc-Action": "open-subtitle-cleaner"}


def test_editor_accepts_only_local_action(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(routes, "launch_subtitle_cleaner", launch)
    local = TestClient(app, base_url=URL, client=("127.0.0.1", 53000))
    assert local.post(ENDPOINT).status_code == 403
    assert local.post(ENDPOINT, headers={"Origin": URL}).status_code == 403
    foreign = {**HEADERS, "Origin": "https://example.invalid"}
    assert local.post(ENDPOINT, headers=foreign).status_code == 403
    remote = TestClient(app, base_url=URL, client=("192.0.2.25", 53000))
    assert remote.post(ENDPOINT, headers=HEADERS).status_code == 403
    launch.assert_not_called()
    assert local.post(ENDPOINT, headers=HEADERS).status_code == 204
    launch.assert_called_once_with()


@pytest.mark.parametrize("frozen", [True, False])
def test_editor_uses_fixed_companion_path(monkeypatch, tmp_path: Path, frozen: bool):
    fake_python = tmp_path / "Video2Doc.exe"
    monkeypatch.setattr(system, "sys", SimpleNamespace(executable=str(fake_python), frozen=frozen))
    monkeypatch.setattr(system, "REPOSITORY_DIR", tmp_path)
    monkeypatch.setattr(system, "os", SimpleNamespace(name="nt", environ={}))
    popen = Mock()
    monkeypatch.setattr(system.subprocess, "Popen", popen)
    monkeypatch.setattr(system.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    target = (
        tmp_path / "SubtitleCleaner" / "SubtitleCleaner.exe"
        if frozen
        else tmp_path / "tools" / "subtitle_cleaner" / "SubtitleCleaner.py"
    )
    with pytest.raises(ConflictError, match="找不到"):
        system.launch_subtitle_cleaner()
    popen.assert_not_called()
    target.parent.mkdir(parents=True)
    target.touch()
    system.launch_subtitle_cleaner()
    args, kwargs = popen.call_args
    assert args[0] == ([str(target)] if frozen else [str(fake_python), "-I", "-B", str(target)])
    assert kwargs["cwd"] == target.parent
    assert kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    popen.side_effect = PermissionError()
    with pytest.raises(ConflictError, match="无法启动"):
        system.launch_subtitle_cleaner()


def test_version_matches_ui():
    import json
    from tomllib import loads

    root = Path(__file__).resolve().parents[2]
    package = json.loads((root / "frontend/package.json").read_text(encoding="utf-8"))
    metadata = loads((root / "backend/pyproject.toml").read_text(encoding="utf-8"))
    assert app.version == package["version"] == metadata["project"]["version"]
