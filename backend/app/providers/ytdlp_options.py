from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

from app.core.config import REPOSITORY_DIR
from app.core.errors import PipelineError


def default_ytdlp_executable() -> str:
    bundle = getattr(sys, "_MEIPASS", None)
    candidates = ([Path(bundle) / "tools/yt-dlp.exe"] if bundle else []) + [
        REPOSITORY_DIR / "tools/media/yt-dlp.exe",
    ]
    return next((str(p.resolve()) for p in candidates if p.is_file()), "yt-dlp")


def platform_options(source: str, executable: str) -> list[str]:
    host = (urlparse(source).hostname or "").lower()
    youtube = host in {"youtu.be", "youtube.com", "youtube-nocookie.com"} or host.endswith((".youtube.com", ".youtube-nocookie.com"))
    if youtube and Path(executable).name.lower() == "yt-dlp.exe" and executable == default_ytdlp_executable() and shutil.which("node"):
        return ["--js-runtimes", "node"]
    return []


def resolve_cookie_file(value: str, *, require_absolute: bool = False) -> str | None:
    """Validate an exported cookie file without exposing any cookie values."""
    value = value.strip()
    if not value:
        return None
    if len(value) > 1 and value[0] == value[-1] and value[0] in {"\"", "'"}:
        value = value[1:-1]
    if "\x00" in value or not value:
        raise PipelineError("MEDIA_COOKIES_INVALID", "Cookie 文件路径无效，请重新选择文件")
    path = Path(value).expanduser()
    if require_absolute and not path.is_absolute():
        raise PipelineError("MEDIA_COOKIES_INVALID", "Cookie 文件必须使用绝对路径")
    try:
        if not path.is_file():
            raise PipelineError("MEDIA_COOKIES_MISSING", "配置的登录 Cookie 文件不存在，请检查路径")
        with path.open(encoding="utf-8-sig") as stream:
            header = stream.readline(256).strip()
        if header not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
            raise PipelineError(
                "MEDIA_COOKIES_INVALID",
                "Cookie 文件必须是 Netscape cookies.txt 格式，不能使用 JSON 或网页文件",
            )
        return str(path.resolve())
    except (OSError, UnicodeError, ValueError) as exc:
        raise PipelineError(
            "MEDIA_COOKIES_INVALID", "无法读取 Cookie 文件，请检查文件格式和读取权限"
        ) from exc


def authentication_options(
    source: str = "", *, cookies_file: str | None = None, allow_invalid: bool = False,
) -> list[str]:
    """Build explicit cookie options; automatic recovery is handled separately."""
    value = cookies_file if cookies_file is not None else os.getenv(
        "VIDEO2DOC_YTDLP_COOKIES_FILE", ""
    )
    options = ["--proxy", ""] if urlparse(source).hostname in {"127.0.0.1", "localhost", "::1"} else []
    try:
        path = resolve_cookie_file(value)
    except PipelineError:
        if not allow_invalid:
            raise
        path = None
    return [*options, "--cookies", path] if path else options


def translate_ytdlp_error(exc: PipelineError) -> PipelineError | None:
    if exc.code in {"PROCESS_CANCELLED", "PROCESS_TIMEOUT", "backend_shutdown", "PROCESS_UNAVAILABLE"}:
        return None
    if exc.code.startswith(("MEDIA_LOGIN", "MEDIA_COOKIES")):
        return exc
    detail = (exc.technical_detail or "").casefold()
    if any(marker in detail for marker in (
        "confirm you’re not a bot", "confirm you're not a bot", "confirm you are not a bot",
    )):
        return PipelineError(
            "MEDIA_LOGIN_REQUIRED",
            "YouTube 要求登录并完成人机验证。请先在浏览器打开原视频完成验证，"
            "再到“应用设置 → 视频网站登录”配置导出的 cookies.txt，保存后重试此任务。"
            "也可导入已下载的本地音视频；重复重试不会自动解除验证。",
            technical_detail=exc.technical_detail, log_path=exc.log_path,
        )
    if any(marker in detail for marker in (
        "xiaohongshu.com/login", "login required", "sign in", "log in", "login_required",
        "cookies are no longer valid", "cookies have expired", "fresh cookies", "cookies are needed",
    )):
        return PipelineError(
            "MEDIA_LOGIN_REQUIRED",
            "视频平台要求登录，当前链接无法匿名下载。请在“应用设置 → 视频网站登录”"
            "配置有效的 cookies.txt 后重试，也可使用环境变量 VIDEO2DOC_YTDLP_COOKIES_FILE；"
            "或导入已下载的本地音视频、可访问的媒体直链。",
            technical_detail=exc.technical_detail, log_path=exc.log_path,
        )
    if any(marker in detail for marker in ("drm protected", "drm-protected", "this video is drm")):
        return PipelineError("MEDIA_DRM_RESTRICTED", "此网页只提供受 DRM 保护的媒体。", log_path=exc.log_path)
    if any(marker in detail for marker in ("not available in your country", "blocked in your country", "geo-restricted")):
        return PipelineError("MEDIA_REGION_RESTRICTED", "平台限制了此视频在当前地区的播放。", log_path=exc.log_path)
    if "requested format is not available" in detail:
        return PipelineError("VIDEO_QUALITY_UNAVAILABLE", "当前网页没有提供所请求的媒体格式，请刷新画质列表或选择自动。", log_path=exc.log_path)
    if "unsupported url" in detail:
        return PipelineError(
            "MEDIA_URL_UNSUPPORTED", "下载器暂不支持此链接，请使用视频详情页链接或导入本地音视频",
            technical_detail=exc.technical_detail, log_path=exc.log_path,
        )
    return None
