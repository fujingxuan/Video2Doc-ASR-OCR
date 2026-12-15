"""Inspect one page or one bounded page of a playlist without downloading media."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from app.core.errors import AppError, PipelineError
from app.core.media_input import normalize_media_url
from app.providers.process import ExternalProcessRunner
from app.providers.video_formats import positive, video_tracks
from app.providers.website_auth import AuthenticatedYtDlpRunner
from app.providers.ytdlp_options import authentication_options, default_ytdlp_executable, platform_options, translate_ytdlp_error


def describe_page(source: str, metadata: dict, start: int) -> dict:
    playlist = metadata.get("_type") in {"playlist", "multi_video"}
    raw = metadata.get("entries") or []
    entries = []
    seen = set()
    for index, item in enumerate(raw[:100], start):
        if not isinstance(item, dict):
            continue
        url = item.get("webpage_url") or item.get("url")
        if not isinstance(url, str) or url in seen:
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                continue
        except ValueError:
            continue
        seen.add(url)
        entries.append({"source": url, "title": str(item.get("title") or url)[:300], "index": index})
    return {
        "source": source, "title": str(metadata.get("title") or source)[:300],
        "platform": str(metadata.get("extractor_key") or metadata.get("extractor") or urlsplit(source).hostname),
        "duration": positive(metadata.get("duration")), "playlist": playlist, "entries": entries,
        "next_start": start + 100 if len(raw) > 100 else None,
        "tracks": list(reversed(video_tracks(metadata))),
    }


async def preview_web(source, start, settings, cancel_check, *, collection=False):
    try:
        source = normalize_media_url(source)
    except ValueError as exc:
        raise AppError(str(exc), code="invalid_media_input") from exc
    executable = (settings.ytdlp_path if settings else None) or default_ytdlp_executable()
    runner = AuthenticatedYtDlpRunner(ExternalProcessRunner(), source, enabled=False, progress=lambda *_: None)
    try:
        with TemporaryDirectory(prefix="video2doc-preview-") as directory:
            result = await runner.run([
                executable, "--ignore-config", "--encoding", "utf-8", "--dump-single-json",
                "--no-warnings", "--yes-playlist" if collection else "--no-playlist", "--flat-playlist", "--ignore-no-formats-error",
                "--playlist-start", str(start), "--playlist-end", str(start + 100), "--socket-timeout", "12",
                "--extractor-retries", "1", *platform_options(source, executable),
                *authentication_options(source, cookies_file=settings.ytdlp_cookies_file if settings else None),
                "--", source,
            ], cwd=Path(directory), log_dir=Path(directory), log_name="preview",
                timeout_seconds=55, cancel_check=cancel_check)
            metadata = json.loads("\n".join(result.stdout_lines))
            if not isinstance(metadata, dict):
                raise ValueError("Missing metadata")
            return describe_page(source, metadata, start)
    except PipelineError as exc:
        translated = translate_ytdlp_error(exc)
        raise AppError(translated.user_message if translated else "无法读取网页信息，请检查链接、网站登录状态和下载器设置。",
                       code=translated.code if translated else "media_preview_unavailable") from exc
    except ValueError as exc:
        raise AppError("下载器返回的网页信息不完整。", code="media_preview_invalid") from exc
