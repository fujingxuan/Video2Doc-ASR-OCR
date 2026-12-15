from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.db.base import Base
from app.schemas.api import SettingsUpdate
from app.services.settings import SettingsService


@pytest.fixture
def service():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield SettingsService(session)
    engine.dispose()


def test_login_recovery_is_enabled_by_default_and_can_be_disabled(service):
    assert service.get().ytdlp_auto_login is True
    assert service.update(SettingsUpdate(ytdlp_auto_login=False)).ytdlp_auto_login is False
    assert service.update(SettingsUpdate(ytdlp_auto_login=True)).ytdlp_auto_login is True


def test_cookie_setting_saves_only_path_and_can_be_cleared(service, tmp_path: Path):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tlogin\tprivate-value\n")
    updated = service.update(SettingsUpdate(ytdlp_cookies_file=str(path)))
    assert updated.ytdlp_cookies_file == str(path.resolve())
    assert "private-value" not in updated.model_dump_json()
    assert service.get().ytdlp_cookies_file == str(path.resolve())
    assert service.update(SettingsUpdate(ytdlp_cookies_file="")).ytdlp_cookies_file is None


@pytest.mark.parametrize("value", ["cookies.txt", "missing/cookies.txt"])
def test_relative_cookie_paths_are_rejected_before_saving(service, value):
    with pytest.raises(ConflictError):
        service.update(SettingsUpdate(ytdlp_cookies_file=value))
    assert service.get().ytdlp_cookies_file is None


def test_invalid_cookie_format_is_rejected_without_exposing_values(service, tmp_path: Path):
    path = tmp_path / "cookies.json"
    path.write_text('{"login":"private-value"}')
    with pytest.raises(ConflictError) as error:
        service.update(SettingsUpdate(ytdlp_cookies_file=str(path)))
    assert "private-value" not in error.value.message
    assert service.get().ytdlp_cookies_file is None


def test_null_auto_login_cannot_corrupt_non_nullable_setting():
    with pytest.raises(ValidationError):
        SettingsUpdate(ytdlp_auto_login=None)
