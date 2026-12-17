"""Standalone downloads. No model runtime or document processing is involved."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.errors import PipelineCancelled, PipelineError, PipelineInterrupted
from app.providers.download_extras import fetch_extra
from app.providers.asr import format_srt_time
from app.providers.media import MediaSourceResolver, FfprobeProvider, classify_input, parse_ffmpeg_progress
from app.providers.process import ExternalProcessRunner, process_registry
from app.providers.subtitle_cleanup import clean_subtitle
from app.providers.subtitles import YtDlpSubtitleSource, import_subtitle, subtitle_languages
from app.storage.export_paths import EXPORT_FOLDERS, export_directory
from app.storage.workspace import WorkspacePaths, read_json, safe_filename, write_json


async def run_download(
    *, task_id: int, source: str, source_type: str, paths: WorkspacePaths,
    snapshot: dict, tracker: Any, cancelled: Any, cookies_file: str | None, auto_login: bool,
) -> dict:
    mode = snapshot["output_mode"]
    options = snapshot.get("download_options") or {}
    tools = snapshot.get("tools") or {}
    tracker.start("INPUT_VALIDATE", message="正在验证下载来源")
    kind, normalized = classify_input(source, source_type)
    tracker.complete(message="下载来源有效")
    tracker.start("DOWNLOAD_ACQUIRE", message="正在获取字幕" if mode == "SUBTITLE" else "正在下载媒体")
    title = snapshot.get("input", {}).get("title") or source
    details: dict = {}
    executable = str(tools.get("ytdlp") or "yt-dlp")
    if mode in {"COVER", "DANMAKU"}:
        local_file, detected = await fetch_extra(mode, options.get("danmaku_format", "xml"), normalized, paths,
                                                 executable, cookies_file, auto_login, cancelled, tracker.progress)
        title = _download_title(title, source, detected)
        tracker.complete(message="平台附件已获取")
        tracker.start("DOWNLOAD_CONVERT", message="正在校验附件")
    elif mode == "SUBTITLE":
        subtitle = await YtDlpSubtitleSource(
            str(tools.get("ytdlp") or "yt-dlp"), cookies_file=cookies_file, auto_login=auto_login,
            languages=subtitle_languages(options.get("subtitle_language", "auto")),
            policy=options.get("subtitle_policy", "prefer_manual"),
        ).acquire(normalized, paths, cancel_check=cancelled, progress=tracker.progress)
        metadata = read_json(paths.metadata / "ytdlp.json") or {}
        title = _download_title(title, source, metadata.get("title"))
        tracker.complete(message="平台字幕获取完成", output_artifacts=[subtitle.path, subtitle.manifest_path])
        tracker.start("DOWNLOAD_CONVERT", message="正在整理字幕时间轴")
        extension = options.get("subtitle_format", "srt")
        local_file = paths.output / f"download.{extension}"
        cue_count = _write_subtitle(subtitle, local_file)
        details = {"language": subtitle.language, "source_kind": subtitle.source_kind,
                   "provider": subtitle.provider, "cue_count": cue_count}
    else:
        acquired = await MediaSourceResolver(
            str(tools.get("ytdlp") or "yt-dlp"), audio_only=mode == "AUDIO",
            cookies_file=cookies_file, auto_login=auto_login,
            ffmpeg_executable=str(tools.get("ffmpeg") or "ffmpeg"), download_options=options,
        ).acquire(normalized, kind, paths, cancel_check=cancelled, progress=tracker.progress)
        media_path = Path(acquired.local_media_path)
        title = _download_title(title, source, acquired.title)
        write_json(paths.metadata / "media_acquisition.json", acquired.to_dict())
        tracker.complete(message="媒体下载完成", output_artifacts=[str(media_path)])
        tracker.start("DOWNLOAD_CONVERT", message="正在校验视频" if mode == "VIDEO" else "正在提取音频")
        probe = FfprobeProvider(str(tools.get("ffprobe") or "ffprobe"))
        info = await probe.probe(media_path, paths, cancel_check=cancelled)
        write_json(paths.metadata / "media_info.json", info.to_dict())
        # Bangumi can serve a short, playable preview as a successful MP4
        # download. Ignore rounding and ordinary container timing differences.
        if (kind == "URL" and acquired.provider == "yt-dlp" and acquired.duration and info.duration
                and acquired.duration - info.duration > max(5, acquired.duration * 0.05)):
            metadata = read_json(paths.metadata / "ytdlp.json") or {}
            if metadata.get("extractor_key") == "BiliBiliBangumi":
                # yt-dlp otherwise reuses the finished preview on a signed-in retry.
                if media_path.resolve().is_relative_to(paths.media.resolve()) and media_path.stem == "source":
                    media_path.unlink(missing_ok=True)
                raise PipelineError(
                    "MEDIA_LOGIN_REQUIRED",
                    f"网页标注全长 {acquired.duration:.0f} 秒，实际仅下载 {info.duration:.0f} 秒，"
                    "可能是试看片段。请登录有播放权限的 B 站账号后重试。",
                    retryable=True,
                )
        if mode == "VIDEO":
            if not info.has_video:
                raise PipelineError("NO_VIDEO_STREAM", "该链接没有可下载的视频画面")
            stream = info.video_streams[0]
            cap = options.get("video_quality")
            if cap and (not stream.width or not stream.height or min(stream.width, stream.height) > cap):
                raise PipelineError("VIDEO_QUALITY_MISMATCH", "下载文件的实际分辨率不符合所选上限。")
            details.update(width=stream.width, height=stream.height, fps=stream.frame_rate, codec=stream.codec)
            local_file = media_path
        else:
            if not info.has_audio or info.selected_audio_stream is None:
                raise PipelineError("NO_AUDIO_STREAM", "媒体中没有可提取的音频")
            extension = options.get("audio_format", "mp3")
            if extension == "original":
                extension = "mka"
            local_file = paths.audio / f"download.{extension}"
            partial = paths.audio / f"download.part.{extension}"
            codec = {"mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
                     "m4a": ["-c:a", "aac", "-b:a", "192k"],
                     "mka": ["-c:a", "copy"], "wav": ["-c:a", "pcm_s16le"]}[extension]
            try:
                await ExternalProcessRunner().run([
                    str(tools.get("ffmpeg") or "ffmpeg"), "-y", "-nostdin", "-i", str(media_path),
                    "-map", f"0:{info.selected_audio_stream}", "-vn", *codec,
                    "-progress", "pipe:1", "-nostats", str(partial),
                ], cwd=paths.root, log_dir=paths.logs, log_name="ffmpeg_download_audio",
                    timeout_seconds=get_settings().media_process_timeout_seconds,
                    cancel_check=cancelled, stdout_callback=lambda line: tracker.progress(
                        parse_ffmpeg_progress(line, info.duration), "正在提取音频"))
                if not partial.is_file() or not partial.stat().st_size:
                    raise PipelineError("AUDIO_EXTRACTION_FAILED", "未生成完整音频文件")
                converted = await probe.probe(partial, paths, cancel_check=cancelled, artifact_name="download_audio_probe")
                if not converted.has_audio or converted.has_video:
                    raise PipelineError("AUDIO_EXTRACTION_FAILED", "音频文件未通过校验")
                partial.replace(local_file)
            finally:
                partial.unlink(missing_ok=True)
        details.update(duration=info.duration, provider=acquired.provider)
    tracker.complete(message="下载成品校验完成", output_artifacts=[str(local_file)])
    tracker.start("DOWNLOAD_EXPORT", message="正在保存下载成品")
    stem = f"{safe_filename(title, max_length=100)}-{task_id}"
    files = [(mode, "", local_file)]
    warnings = []
    if mode == "VIDEO":
        extras = [("SUBTITLE", lang) for lang in dict.fromkeys(options.get("subtitle_languages") or [])]
        if options.get("include_cover"):
            extras.append(("COVER", "COVER"))
        if options.get("include_danmaku"):
            extras.append(("DANMAKU", "DANMAKU"))
        for file_mode, key in extras:
            label = EXPORT_FOLDERS[file_mode]
            tracker.progress(None, f"正在获取{label} · {key}")
            try:
                if file_mode in {"COVER", "DANMAKU"}:
                    file, _ = await fetch_extra(key, options.get("danmaku_format", "xml"), normalized, paths,
                                                executable, cookies_file, False, cancelled, tracker.progress)
                else:
                    subtitle = await YtDlpSubtitleSource(
                        executable, cookies_file=cookies_file, languages=(key,),
                        policy=options.get("subtitle_policy", "prefer_manual"),
                    ).acquire(normalized, paths, cancel_check=cancelled, progress=tracker.progress)
                    file = paths.source / f"{key}.{options.get('subtitle_format', 'srt')}"
                    _write_subtitle(subtitle, file)
                files.append((file_mode, key.lower(), file))
            except PipelineError as exc:
                if exc.code in {"PROCESS_CANCELLED", "backend_shutdown"}:
                    raise
                warnings.append(f"{label}（{key}）：{exc.user_message}")
    records = []
    written = []
    export_root = Path(snapshot["paths"]["inbox"])
    shared_root = export_root.resolve() == paths.output.resolve()

    async def save(file: Path, file_mode: str, name: str, *, cleaned: bool = False) -> Path:
        destination = export_directory(export_root, file_mode)
        workspace_dir = paths.output / destination.name if shared_root else paths.output
        workspace_file = await _copy_unique(file, workspace_dir / name, cancelled)
        written.append(workspace_file)
        export_file = workspace_file
        if destination.resolve() != workspace_dir.resolve():
            export_file = await _copy_unique(workspace_file, destination / name, cancelled)
            written.append(export_file)
        records.append({"output_mode": file_mode, "artifact_path": workspace_file.relative_to(paths.root).as_posix(),
                        "output_path": str(workspace_file), "export_path": str(export_file),
                        "filename": export_file.name, "size_bytes": workspace_file.stat().st_size,
                        **({"cleaned": True} if cleaned else {})})
        return export_file

    try:
        for file_mode, tag, file in files:
            name = stem + (f".{tag}" if tag else "") + file.suffix.lower()
            exported = await save(file, file_mode, name)
            if file_mode == "SUBTITLE" and options.get("clean_subtitles"):
                tracker.progress(None, f"正在本地清洗字幕 · {exported.name}")
                previous = len(written)
                try:
                    text = await clean_subtitle(file, paths.intermediate)
                    await save(text, file_mode, exported.with_suffix(".清洗.txt").name, cleaned=True)
                except (OSError, ValueError) as exc:
                    # The TXT is optional. Keep the playable original and report the problem.
                    for partial in written[previous:]:
                        partial.unlink(missing_ok=True)
                    del written[previous:]
                    warnings.append(f"{exported.name} 清洗失败，已保留带时间轴的字幕。{exc}")
        result = {"schema_version": 1, "title": title, "source_url": normalized,
                  **records[0], **details, "attachments": records[1:], "warnings": warnings}
        write_json(paths.output / "download.json", result)
    except BaseException:
        for file in written:
            file.unlink(missing_ok=True)
        raise
    tracker.complete(message="下载成品已保存", output_artifacts=[str(file) for file in written])
    return result


def _write_subtitle(subtitle, local_file: Path) -> int:
    imported = import_subtitle(Path(subtitle.path), language=subtitle.language)
    blocks = []
    for index, segment in enumerate(imported.segments, 1):
        if segment.start_time is None or segment.end_time is None:
            raise PipelineError("SUBTITLE_INVALID", "平台字幕缺少时间轴，无法导出")
        start, end = format_srt_time(segment.start_time), format_srt_time(segment.end_time)
        text = segment.text.replace("\r", "").replace("-->", "→")
        if local_file.suffix == ".vtt":
            start, end = start.replace(",", "."), end.replace(",", ".")
        blocks.append(f"{index}\n{start} --> {end}\n{text}")
    local_file.write_text(("WEBVTT\n\n" if local_file.suffix == ".vtt" else "") + "\n\n".join(blocks) + "\n", encoding="utf-8")
    return len(blocks)


def _download_title(current: str, source: str, detected: str | None) -> str:
    return detected if detected and current in {source, Path(source).name, Path(source).stem} else current


async def _copy_unique(source: Path, destination: Path, cancelled: Any) -> Path:
    """Exclusive creation protects other tasks and user files, even under concurrency."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    index = 1
    while True:
        target = destination if index == 1 else destination.with_stem(f"{destination.stem} ({index})")
        try:
            output = target.open("xb")
            break
        except FileExistsError:
            index += 1
    try:
        with output, source.open("rb") as incoming:
            while block := incoming.read(1024 * 1024):
                if process_registry.shutting_down:
                    raise PipelineInterrupted(stage="DOWNLOAD_EXPORT")
                if cancelled():
                    raise PipelineCancelled(stage="DOWNLOAD_EXPORT")
                output.write(block)
                await asyncio.sleep(0)
        return target
    except BaseException:
        target.unlink(missing_ok=True)
        raise
