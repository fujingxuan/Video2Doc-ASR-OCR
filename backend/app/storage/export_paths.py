"""Resolve the selected export root separately from its per-type folders."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from app.core.config import get_settings
from app.core.errors import ConflictError, PipelineError

if TYPE_CHECKING:
    from app.models import AppSetting


EXPORT_FOLDERS = {
    "DOCUMENT": "文档",
    "VIDEO": "视频",
    "AUDIO": "音频",
    "SUBTITLE": "字幕",
    "COVER": "封面",
    "DANMAKU": "弹幕",
}


def export_directory(root: Path, mode: str) -> Path:
    folder = root / EXPORT_FOLDERS[mode]
    # A pre-existing junction or symlink must not redirect exports elsewhere.
    if folder.resolve() != root.resolve() / folder.name or folder.is_symlink():
        raise PipelineError("EXPORT_PATH_INVALID", f"导出子目录不能是目录链接：{folder}")
    if folder.exists() and not folder.is_dir():
        raise PipelineError("EXPORT_PATH_INVALID", f"导出子目录已被同名文件占用：{folder}")
    return folder


def configured_export_target(settings: AppSetting) -> tuple[str, str]:
    configured_inbox = settings.inbox_path
    if settings.obsidian_vault_path:
        vault = Path(settings.obsidian_vault_path)
        if configured_inbox and Path(configured_inbox).is_absolute():
            inbox = Path(configured_inbox)
            try:
                relative = inbox.relative_to(vault)
            except ValueError as exc:
                raise ConflictError(
                    "Absolute Inbox path must be inside the configured Obsidian Vault"
                ) from exc
            return str(vault), relative.as_posix() or "."
        relative = Path(configured_inbox or "Inbox")
        if relative.is_absolute() or ".." in relative.parts:
            raise ConflictError("Inbox path must be relative to the configured Vault")
        return str(vault), relative.as_posix()
    inbox = Path(configured_inbox) if configured_inbox else get_settings().inbox_dir
    if not inbox.is_absolute():
        raise ConflictError("A relative Inbox path requires a configured Obsidian Vault")
    return str(inbox.parent), inbox.name
