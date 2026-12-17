from __future__ import annotations

import copy
import logging
import os
from dataclasses import replace
from pathlib import Path

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.errors import PipelineCancelled, PipelineError, PipelineInterrupted
from app.core.credentials import resolve_model_credential
from app.core.secrets import SecretStorageError
from app.db.session import SessionLocal
from app.documents.builder import build_document
from app.documents.editor import (
    FaithfulTextEditor,
    PROMPT_VERSION,
    build_full_article_document,
)
from app.documents.exporter import ExportConfig, ExportResult, export_document_bundle
from app.documents.faithfulness import validate_document_faithfulness
from app.documents.ir import Document
from app.models import (
    AppSetting,
    DocumentArtifact,
    MarkdownExport,
    Task,
    TaskStageRun,
    TextEditRun,
)
from app.models.entities import utcnow
from app.pipeline.model_usage import stage_model_usage
from app.pipeline.admission import processing_admission
from app.pipeline.asr_quality import recover_repetition
from app.providers.asr import (
    AsrRequest,
    AsrResult,
    AudioChunk,
    AudioChunker,
    DashScopeFunAsrProvider,
    OpenAICompatibleAsrProvider,
    UnifiedAsrGatewayProvider,
    combine_asr_results,
    load_asr_gateway_credentials,
    load_asr_credentials,
    normalize_asr_response,
    normalize_dashscope_response,
    save_transcript_artifacts,
    validate_segments,
)
from app.providers.frames import FrameExtractionConfig, VideoFrameExtractor
from app.providers.subtitle_cleanup import clean_subtitle
from app.providers.fusion import build_fusion_timeline, save_fusion_artifacts
from app.providers.media import (
    FfmpegProvider,
    FfprobeProvider,
    MediaAcquisitionResult,
    MediaInfo,
    MediaSourceResolver,
    MediaStream,
    classify_input,
    media_acquisition_from_ytdlp_metadata,
    media_info_from_ytdlp_metadata,
)
from app.providers.managed_runtime import ensure_managed_gateway, release_managed_gateway
from app.providers.process import process_registry
from app.providers.subtitles import (
    EmbeddedCaptionOcrSource,
    YtDlpSubtitleSource,
    import_subtitle,
    subtitle_languages,
)
from app.providers.ocr_timeline import (
    build_ocr_timeline,
    recognize_retained_frames,
    save_ocr_timeline,
)
from app.storage.export_paths import export_directory
from app.storage.workspace import (
    WorkspacePaths,
    append_task_log,
    read_json,
    write_artifact_index,
    write_json,
    write_task_state,
)


logger = logging.getLogger(__name__)


STAGE_RANGES: dict[str, tuple[int, int]] = {
    "DOWNLOAD_ACQUIRE": (2, 75),
    "DOWNLOAD_CONVERT": (75, 90),
    "DOWNLOAD_EXPORT": (90, 99),
    "INPUT_VALIDATE": (0, 2),
    "MEDIA_ACQUIRE": (2, 9),
    "MEDIA_PROBE": (9, 14),
    "AUDIO_EXTRACT": (14, 23),
    "AUDIO_VALIDATE": (23, 25),
    "AUDIO_READY": (25, 25),
    "AUDIO_CHUNK": (25, 29),
    "ASR_TRANSCRIBE": (29, 47),
    "ASR_COMBINE": (47, 51),
    "ASR_VALIDATE": (51, 54),
    "SUBTITLE_IMPORT": (25, 47),
    "SUBTITLE_NORMALIZE": (47, 51),
    "SUBTITLE_VALIDATE": (51, 54),
    "FRAME_EXTRACT": (54, 63),
    "FRAME_DEDUP": (63, 67),
    "OCR_RECOGNIZE": (67, 79),
    "OCR_TIMELINE": (79, 83),
    "FUSION_BUILD": (83, 87),
    "FUSION_VALIDATE": (87, 89),
    "DOCUMENT_BUILD": (89, 92),
    "TEXT_EDIT": (92, 94),
    "MANUAL_REVIEW": (94, 94),
    "MARKDOWN_RENDER": (94, 97),
    "OBSIDIAN_EXPORT": (97, 99),
    "FINALIZE": (99, 100),
}


class StageTracker:
    def __init__(self, task_id: int, workspace: Path, snapshot: dict) -> None:
        self.task_id = task_id
        self.workspace = workspace
        self.snapshot = snapshot
        self.stage: str | None = None
        self.attempt: int | None = None

    def start(
        self,
        stage: str,
        *,
        message: str,
        input_artifacts: list[str] | None = None,
        log_path: str | None = None,
    ) -> None:
        if process_registry.shutting_down:
            raise PipelineInterrupted(stage=stage)
        with SessionLocal() as session:
            task = session.get(Task, self.task_id)
            if not task:
                raise PipelineError("WORKSPACE_ERROR", "任务已不存在")
            if task.cancel_requested:
                raise PipelineCancelled(stage=stage)
            self.stage = stage
            self.attempt = task.attempt
            run = TaskStageRun(
                task_id=task.id,
                attempt=task.attempt,
                stage=stage,
                status="PROCESSING",
                progress=0,
                message=message,
                started_at=utcnow(),
                input_artifacts=input_artifacts,
                model_usage=stage_model_usage(stage, self.snapshot),
                log_path=log_path,
            )
            session.add(run)
            task.current_stage = stage
            task.progress = STAGE_RANGES[stage][0]
            session.commit()
        append_task_log(self.workspace, f"Started real stage {stage}: {message}")
        self._write_state(message)

    def progress(self, fraction: float | None, message: str) -> None:
        if not self.stage or self.attempt is None:
            return
        if process_registry.shutting_down:
            raise PipelineInterrupted(stage=self.stage)
        stage_progress = None if fraction is None else round(max(0.0, min(1.0, fraction)) * 100)
        start, end = STAGE_RANGES[self.stage]
        overall = start if fraction is None else round(start + (end - start) * fraction)
        with SessionLocal() as session:
            task = session.get(Task, self.task_id)
            if not task or task.cancel_requested:
                raise PipelineCancelled(stage=self.stage)
            run = _current_stage(session, self.task_id, self.attempt, self.stage)
            if run:
                if stage_progress is not None:
                    run.progress = stage_progress
                run.message = message[:1000]
            task.progress = overall
            session.commit()
        self._write_state(message)

    def complete(self, *, message: str, output_artifacts: list[str] | None = None) -> None:
        if not self.stage or self.attempt is None:
            return
        _start, end = STAGE_RANGES[self.stage]
        with SessionLocal() as session:
            task = session.get(Task, self.task_id)
            run = _current_stage(session, self.task_id, self.attempt, self.stage)
            if run:
                run.status = "COMPLETED"
                run.progress = 100
                run.message = message
                run.output_artifacts = output_artifacts
                run.finished_at = utcnow()
            if task:
                task.progress = end
            session.commit()
        append_task_log(self.workspace, f"Completed real stage {self.stage}: {message}")
        self._write_state(message)

    def fail(self, error: PipelineError, status: str) -> None:
        if not self.stage or self.attempt is None:
            return
        with SessionLocal() as session:
            run = _current_stage(session, self.task_id, self.attempt, self.stage)
            if run:
                run.status = status
                run.message = error.user_message
                run.error_message = error.user_message
                run.technical_error = error.technical_detail
                run.retryable = error.retryable
                run.log_path = error.log_path or run.log_path
                run.finished_at = utcnow()
            session.commit()

    def _write_state(self, message: str) -> None:
        with SessionLocal() as session:
            task = session.get(Task, self.task_id)
            if task:
                write_task_state(
                    self.workspace,
                    {
                        "task_id": task.id,
                        "status": task.status,
                        "stage": task.current_stage,
                        "progress": task.progress,
                        "message": message,
                        "attempt": task.attempt,
                    },
                )


async def run_real_pipeline(task_id: int) -> None:
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        if not task:
            return
        snapshot = copy.deepcopy(task.snapshot.snapshot_json)
        workspace = Path(task.workspace_path)
        source = task.source
        source_type = task.source_type
        attempt = task.attempt
        review_submission_path = task.review_submission_path
        # Login credentials are resolved anew on every attempt, including old failed tasks.
        app_settings = session.get(AppSetting, 1)
        cookies_file = app_settings.ytdlp_cookies_file if app_settings else None
        auto_login = app_settings.ytdlp_auto_login if app_settings else True
    paths = WorkspacePaths.from_root(workspace)
    paths.create()
    tracker = StageTracker(task_id, workspace, snapshot)
    runtime_gateways = snapshot.get("gateways")
    cleanup_asr_gateway = (
        runtime_gateways.get("asr") if isinstance(runtime_gateways, dict) else None
    )
    cleanup_ocr_gateway = (
        runtime_gateways.get("ocr") if isinstance(runtime_gateways, dict) else None
    )

    def cancelled() -> bool:
        with SessionLocal() as session:
            task = session.get(Task, task_id)
            return task is None or task.cancel_requested

    admitted = False
    try:
        if snapshot.get("output_mode", "DOCUMENT") != "DOCUMENT":
            from app.pipeline.downloads import run_download

            result = await run_download(
                task_id=task_id, source=source, source_type=source_type, paths=paths,
                snapshot=snapshot, tracker=tracker, cancelled=cancelled,
                cookies_file=cookies_file, auto_login=auto_login,
            )
            with SessionLocal() as session:
                download_task = session.get(Task, task_id)
                if download_task:
                    download_task.output_path = result["output_path"]
                    download_task.export_path = result["export_path"]
                    download_task.title = str(result["title"])[:300]
                    media_info_path = paths.metadata / "media_info.json"
                    if media_info_path.is_file():
                        download_task.media_info_path = str(media_info_path)
                    session.commit()
            tracker.start("FINALIZE", message="正在完成下载任务")
            index_path = write_artifact_index(workspace)
            tracker.complete(message="下载完成", output_artifacts=[result["output_path"]])
            _complete_task(task_id, result["output_path"], None, index_path, export_path=result["export_path"])
            write_task_state(workspace, {"task_id": task_id, "status": "COMPLETED", "stage": "COMPLETED", "progress": 100})
            return
        if review_submission_path or snapshot.get("processing", {}).get("text_source") == "SUBTITLE":
            await processing_admission.acquire(task_id, cancelled)
            admitted = True
        if review_submission_path:
            await _resume_manual_review(task_id, attempt, tracker, paths, snapshot,
                                        review_submission_path, cancelled)
            return
        tracker.start("INPUT_VALIDATE", message="正在验证输入来源")
        kind, normalized_source = classify_input(source, source_type)
        source_record = paths.metadata / "input.json"
        write_json(
            source_record,
            {
                "source_type": kind,
                "original_input": source,
                "normalized_input": normalized_source,
            },
        )
        tracker.complete(message="输入来源有效", output_artifacts=[str(source_record)])

        tools = snapshot.get("tools", {})
        ffmpeg_executable = str(tools.get("ffmpeg") or "ffmpeg")
        ffprobe_executable = str(tools.get("ffprobe") or "ffprobe")
        ytdlp_executable = str(tools.get("ytdlp") or "yt-dlp")
        processing = snapshot.get("processing", {})
        subtitle_mode = str(processing.get("text_source") or "ASR") == "SUBTITLE"
        asr_config = snapshot.get("asr") if isinstance(snapshot.get("asr"), dict) else {}
        ocr_config = snapshot.get("ocr") if isinstance(snapshot.get("ocr"), dict) else {}
        gateway_collection = snapshot.get("gateways")
        asr_gateway = (
            gateway_collection.get("asr") if isinstance(gateway_collection, dict) else None
        )
        ocr_gateway = (
            gateway_collection.get("ocr") if isinstance(gateway_collection, dict) else None
        )
        subtitle_config = (
            snapshot.get("subtitle") if isinstance(snapshot.get("subtitle"), dict) else {}
        )
        subtitle_path = str(subtitle_config.get("workspace_path") or "")
        subtitle_language = str(subtitle_config.get("language") or "").strip() or None
        subtitle_provider_name = "imported-subtitle"
        subtitle_model = "not-applicable"
        subtitle_fallback_message: str | None = None

        acquisition_path = paths.metadata / "media_acquisition.json"
        tracker.start(
            "MEDIA_ACQUIRE",
            message="正在获取媒体",
            input_artifacts=[str(source_record)],
        )
        preflight_acquisition: MediaAcquisitionResult | None = None
        subtitle_preflight_error: PipelineError | None = None
        if (
            subtitle_mode
            and not subtitle_path
            and kind == "URL"
        ):
            try:
                subtitle = await YtDlpSubtitleSource(
                    ytdlp_executable, cookies_file=cookies_file, auto_login=auto_login,
                    languages=subtitle_languages(snapshot.get("download_options", {}).get("subtitle_language", "auto")),
                    policy=snapshot.get("download_options", {}).get("subtitle_policy", "prefer_manual"),
                ).acquire(
                    normalized_source,
                    paths,
                    cancel_check=cancelled,
                    progress=tracker.progress,
                )
                subtitle_path = subtitle.path
                subtitle_language = subtitle.language
                subtitle_provider_name = subtitle.provider
                metadata_path = paths.metadata / "ytdlp.json"
                metadata = read_json(metadata_path)
                if not isinstance(metadata, dict):
                    raise PipelineError(
                        "SUBTITLE_FETCH_FAILED",
                        "字幕已获取，但缺少可追溯的媒体元数据",
                    )
                preflight_acquisition = media_acquisition_from_ytdlp_metadata(
                    normalized_source,
                    metadata,
                    metadata_path,
                )
                if processing.get("ocr_enabled"):
                    preflight_acquisition = None
                    tracker.progress(None, "平台字幕已保存，继续获取画面供 OCR 使用")
                else:
                    tracker.progress(1.0, "平台字幕获取完成；已跳过完整视频下载")
            except PipelineError as exc:
                if exc.code in {"PROCESS_CANCELLED", "backend_shutdown", "MEDIA_LOGIN_REQUIRED"}:
                    raise
                subtitle_preflight_error = exc
                append_task_log(workspace, f"平台字幕未获取成功：{exc.code}: {exc.user_message}")
                tracker.progress(None, "平台字幕暂不可用，继续获取媒体以尝试内嵌字幕或语音识别")

        acquisition = preflight_acquisition or _load_acquisition(acquisition_path)
        reusable_acquisition = bool(
            acquisition
            and (
                (
                    acquisition.media_available
                    and acquisition.local_media_path
                    and Path(acquisition.local_media_path).is_file()
                )
                or (not acquisition.media_available and subtitle_mode and subtitle_path
                    and not processing.get("ocr_enabled"))
            )
        )
        if reusable_acquisition:
            tracker.progress(
                1.0,
                (
                    "复用已获取的平台字幕和媒体元数据"
                    if acquisition and not acquisition.media_available
                    else "复用当前任务工作区中的已获取媒体"
                ),
            )
        else:
            acquisition = await MediaSourceResolver(
                ytdlp_executable,
                audio_only=not processing.get("ocr_enabled") and not subtitle_mode,
                cookies_file=cookies_file,
                auto_login=auto_login,
            ).acquire(
                normalized_source,
                kind,
                paths,
                cancel_check=cancelled,
                progress=tracker.progress,
            )
        assert acquisition is not None
        write_json(acquisition_path, acquisition.to_dict())
        if acquisition.title:
            with SessionLocal() as session:
                db_task = session.get(Task, task_id)
                if db_task and db_task.title in {source, Path(source).name, Path(source).stem}:
                    db_task.title = acquisition.title[:300]
                    session.commit()
        acquisition_artifacts = [acquisition.metadata_path, str(acquisition_path)]
        if acquisition.media_available and acquisition.local_media_path:
            acquisition_artifacts.insert(0, acquisition.local_media_path)
        tracker.complete(message="媒体获取完成", output_artifacts=acquisition_artifacts)

        ffprobe = FfprobeProvider(ffprobe_executable)
        media_info_path = paths.metadata / "media_info.json"
        tracker.start(
            "MEDIA_PROBE",
            message=(
                "正在探测音视频流" if acquisition.media_available else "正在读取平台媒体元数据"
            ),
            input_artifacts=(
                [acquisition.local_media_path]
                if acquisition.media_available and acquisition.local_media_path
                else [acquisition.metadata_path]
            ),
            log_path=str(paths.logs / "ffprobe.stderr.log"),
        )
        media_info = _load_media_info(media_info_path)
        if media_info is None:
            if acquisition.media_available:
                media_info = await ffprobe.probe(
                    Path(acquisition.local_media_path), paths, cancel_check=cancelled
                )
            else:
                metadata = read_json(Path(acquisition.metadata_path))
                if not isinstance(metadata, dict):
                    raise PipelineError(
                        "MEDIA_PROBE_FAILED",
                        "平台媒体元数据缺失或损坏",
                    )
                media_info = media_info_from_ytdlp_metadata(
                    metadata,
                    Path(acquisition.metadata_path),
                )
                tracker.progress(1.0, "已从平台元数据读取媒体时长与流信息")
            media_payload = {**acquisition.to_dict(), **media_info.to_dict()}
            write_json(media_info_path, media_payload)
        else:
            tracker.progress(1.0, "复用已探测媒体信息")
        with SessionLocal() as session:
            db_task = session.get(Task, task_id)
            if db_task:
                db_task.media_info_path = str(media_info_path)
                session.commit()
        tracker.complete(
            message=f"探测完成：音频流 {len(media_info.audio_streams)}，视频流 {len(media_info.video_streams)}",
            output_artifacts=[media_info.raw_probe_path, str(media_info_path)],
        )

        if subtitle_mode and not subtitle_path:
            if kind != "URL":
                raise PipelineError(
                    "SUBTITLE_CONFIG_INVALID",
                    "从视频链接抓取字幕仅支持 URL 输入",
                )

            def subtitle_probe_progress(_fraction: float | None, message: str) -> None:
                append_task_log(workspace, message)

            try:
                try:
                    if subtitle_preflight_error is not None:
                        raise subtitle_preflight_error
                    subtitle = await YtDlpSubtitleSource(
                        ytdlp_executable, cookies_file=cookies_file, auto_login=auto_login,
                    ).acquire(
                        normalized_source,
                        paths,
                        cancel_check=cancelled,
                        progress=subtitle_probe_progress,
                    )
                except PipelineError as exc:
                    embedded_fallback = bool(subtitle_config.get("embedded_ocr_fallback"))
                    if exc.code not in {"SUBTITLE_NOT_FOUND", "SUBTITLE_FETCH_FAILED", "SUBTITLE_EMPTY", "PROCESS_TIMEOUT", "YTDLP_UNAVAILABLE"} or not embedded_fallback:
                        raise
                    if not ocr_config:
                        raise PipelineError(
                            "EMBEDDED_SUBTITLE_OCR_REQUIRED",
                            "视频没有平台字幕；识别画面下方内嵌字幕需要选择 OCR 模型",
                        ) from exc
                    if isinstance(ocr_gateway, dict):
                        await ensure_managed_gateway(ocr_gateway, log_dir=paths.logs)
                    subtitle = await EmbeddedCaptionOcrSource().acquire(
                        Path(acquisition.local_media_path),
                        source=normalized_source,
                        duration=float(media_info.duration or 0.0),
                        ffmpeg_executable=ffmpeg_executable,
                        ocr_config=ocr_config,
                        attempt=attempt,
                        paths=paths,
                        cancel_check=cancelled,
                        progress=subtitle_probe_progress,
                        interval_seconds=float(
                            subtitle_config.get("embedded_ocr_interval_seconds", 1.0)
                        ),
                    )
                    await _release_gateway_safely(
                        ocr_gateway,
                        paths=paths,
                        workspace=workspace,
                    )
                subtitle_path = subtitle.path
                subtitle_language = subtitle.language
                subtitle_provider_name = subtitle.provider
                if subtitle.provider == "embedded-caption-ocr":
                    subtitle_model = str(ocr_config.get("model") or subtitle_model)
            except PipelineError as exc:
                if exc.code not in {
                    "SUBTITLE_NOT_FOUND",
                    "EMBEDDED_SUBTITLE_NOT_FOUND",
                    "SUBTITLE_FETCH_FAILED", "SUBTITLE_EMPTY", "PROCESS_TIMEOUT", "YTDLP_UNAVAILABLE",
                }:
                    raise
                if not asr_config:
                    raise PipelineError(
                        "ASR_FALLBACK_UNAVAILABLE",
                        "视频没有可用字幕，且处理方案未配置 ASR 模型",
                        technical_detail=exc.technical_detail or exc.user_message,
                    ) from exc
                subtitle_mode = False
                subtitle_fallback_message = "未发现可用字幕，已自动切换到处理方案中的 ASR 模型"
                append_task_log(workspace, subtitle_fallback_message)

        if subtitle_mode:
            audio_path = Path(subtitle_path)
            audio_info = media_info
        else:
            tracker.start(
                "AUDIO_EXTRACT",
                message="正在提取并标准化音频",
                input_artifacts=[acquisition.local_media_path, str(media_info_path)],
                log_path=str(paths.logs / "ffmpeg_audio.stderr.log"),
            )
            audio_path = paths.audio / "normalized.wav"
            audio_info_path = paths.metadata / "audio_media_info.json"
            audio_info = _load_media_info(audio_info_path)
            if audio_path.is_file() and audio_info is not None:
                tracker.progress(1.0, "复用已完成的标准化音频")
            else:
                audio_path, audio_info = await FfmpegProvider(
                    ffmpeg_executable, ffprobe
                ).normalize_audio(
                    Path(acquisition.local_media_path),
                    media_info,
                    paths,
                    cancel_check=cancelled,
                    progress=tracker.progress,
                )
                write_json(audio_info_path, audio_info.to_dict())
            tracker.complete(
                message="已生成 PCM 16kHz 单声道 WAV",
                output_artifacts=[str(audio_path), str(audio_info_path)],
            )

            tracker.start(
                "AUDIO_VALIDATE",
                message="正在验证标准化音频",
                input_artifacts=[str(audio_path), str(audio_info_path)],
            )
            if (
                not audio_path.is_file()
                or audio_path.stat().st_size <= 44
                or not audio_info.has_audio
                or not audio_info.audio_streams
                or audio_info.audio_streams[0].sample_rate != 16000
                or audio_info.audio_streams[0].channels != 1
            ):
                raise PipelineError("AUDIO_EXTRACTION_FAILED", "标准化音频完整性检查失败")
            tracker.complete(message="标准化音频有效", output_artifacts=[str(audio_path)])

        if not admitted:
            tracker.start("AUDIO_READY", message="音频已就绪，可复制音频；等待前一个任务释放转写资源")
            await processing_admission.acquire(task_id, cancelled)
            admitted = True
            tracker.complete(message="已取得转写资源", output_artifacts=[str(audio_path)])

        if subtitle_mode:
            protocol = subtitle_provider_name
            base_url = ""
            api_key = ""
            model = subtitle_model
        else:
            protocol = str(asr_config.get("provider") or "oneapi-openai-compatible")
            if protocol == "oneapi-openai-compatible":
                base_url, api_key, model = load_asr_credentials(snapshot)
            else:
                asr_config, api_key = load_asr_gateway_credentials(snapshot)
                base_url = str(asr_config["base_url"])
                model = str(asr_config["model"])
        continuous_stream = bool(
            protocol == "dashscope-fun-asr-websocket" and asr_config.get("streaming")
        )
        raw_chunk_seconds = snapshot.get("processing", {}).get(
            "audio_chunk_seconds", get_settings().audio_chunk_seconds
        )
        chunk_seconds = None if continuous_stream else float(raw_chunk_seconds)
        overlap_seconds = (
            0.0 if continuous_stream else float(asr_config.get("overlap_seconds", 5.0))
        )
        if subtitle_mode:
            chunks = [
                AudioChunk(
                    0,
                    0.0,
                    audio_info.duration or 0.0,
                    str(audio_path),
                    provider=protocol,
                    model=model,
                    attempt=attempt,
                )
            ]
        else:
            tracker.start(
                "AUDIO_CHUNK",
                message=(
                    "Fun-ASR 将使用单个连续音频流"
                    if continuous_stream
                    else "正在为长音频生成稳定分块"
                ),
                input_artifacts=[str(audio_path)],
            )
            if continuous_stream:
                if audio_info.duration is None:
                    raise PipelineError("AUDIO_EXTRACTION_FAILED", "无法确定连续音频流时长")
                chunks = [
                    AudioChunk(
                        0,
                        0.0,
                        audio_info.duration,
                        str(audio_path),
                        provider=protocol,
                        model=model,
                        attempt=attempt,
                    )
                ]
                write_json(
                    paths.chunks / "manifest.json",
                    {
                        "schema_version": 2,
                        "strategy": "continuous_stream_no_overlap",
                        "chunk_seconds": None,
                        "step_seconds": None,
                        "overlap_seconds": 0.0,
                        "chunks": [chunks[0].to_manifest_dict()],
                    },
                )
                tracker.progress(1.0, "连续流不重复发送音频，不创建人为重叠分块")
            else:
                chunks = _load_chunks(
                    paths.chunks / "manifest.json",
                    expected_chunk_seconds=chunk_seconds,
                    expected_overlap_seconds=overlap_seconds,
                )
                if not chunks or any(not Path(chunk.path).is_file() for chunk in chunks):
                    chunks = await AudioChunker(ffmpeg_executable).split(
                        audio_path,
                        audio_info.duration,
                        paths,
                        chunk_seconds=chunk_seconds,
                        overlap_seconds=overlap_seconds,
                        provider=protocol,
                        model=model,
                        attempt=attempt,
                        cancel_check=cancelled,
                        progress=tracker.progress,
                    )
                else:
                    tracker.progress(1.0, f"复用 {len(chunks)} 个现有音频分块")
            tracker.complete(
                message=f"音频分块完成，共 {len(chunks)} 块",
                output_artifacts=[chunk.path for chunk in chunks]
                + [str(paths.chunks / "manifest.json")],
            )

        attempt_raw = paths.asr_raw / f"attempt_{attempt:04d}"
        attempt_paths = replace(paths, asr_raw=attempt_raw)
        attempt_paths.asr_raw.mkdir(parents=True, exist_ok=True)
        provider: (
            OpenAICompatibleAsrProvider | UnifiedAsrGatewayProvider | DashScopeFunAsrProvider | None
        ) = None
        provider_options = {
            "base_url": base_url,
            "api_key": api_key,
            "timeout_seconds": float(
                asr_config.get("timeout_seconds", get_settings().asr_request_timeout_seconds)
            ),
            "max_retries": int(asr_config.get("max_retries", get_settings().asr_max_retries)),
        }
        if subtitle_mode:
            provider_name = "imported-subtitle"
        elif protocol == "dashscope-fun-asr-websocket":
            provider = DashScopeFunAsrProvider(
                **provider_options,
                workspace_id=os.getenv("DASHSCOPE_WORKSPACE_ID", "").strip() or None,
            )
        elif protocol == "video2doc-asr-http-v1":
            provider = UnifiedAsrGatewayProvider(**provider_options)
        elif protocol == "oneapi-openai-compatible":
            provider = OpenAICompatibleAsrProvider(**provider_options)
        else:
            raise PipelineError("ASR_CONFIG_INVALID", f"不支持的 ASR Gateway 协议：{protocol}")
        if provider is not None:
            provider_name = provider.name
        tracker.start(
            "SUBTITLE_IMPORT" if subtitle_mode else "ASR_TRANSCRIBE",
            message=(
                "正在从视频链接抓取字幕并跳过 ASR"
                if subtitle_mode
                else subtitle_fallback_message or "正在提交 ASR 分块"
            ),
            input_artifacts=(
                (
                    [subtitle_path]
                    if subtitle_path
                    else [str(source_record), acquisition.metadata_path]
                )
                if subtitle_mode
                else [chunk.path for chunk in chunks]
            ),
        )
        if not subtitle_mode and isinstance(asr_gateway, dict):
            started = await ensure_managed_gateway(asr_gateway, log_dir=paths.logs)
            if started:
                tracker.progress(None, "本地 ASR Gateway 已按需启动，正在提交音频")
        results: list[AsrResult] = []
        quality_diagnostics: list[dict] = []
        language = asr_config.get("language")
        timestamp_granularity = (
            asr_gateway.get("timestamp_strategy") if isinstance(asr_gateway, dict) else None
        ) or "segment"
        if subtitle_mode:
            provider_name = subtitle_provider_name
            imported = import_subtitle(
                Path(subtitle_path),
                language=subtitle_language or "zh",
                provider=provider_name,
            )
            results.append(
                AsrResult(
                    provider=provider_name,
                    model=model,
                    language=subtitle_language or "zh",
                    chunk_index=0,
                    raw_response_reference=subtitle_path,
                    segments=tuple(imported.segments),
                )
            )
            tracker.progress(
                1.0,
                f"已从链接抓取并导入 {len(imported.segments)} 条字幕"
                f"（{subtitle_language or '未知语言'} / "
                f"{imported.subtitle_format.upper()} / {imported.encoding}）",
            )
        elif continuous_stream:
            assert provider is not None
            reusable = _find_reusable_asr_response(paths.asr_raw, attempt, 0)
            request = AsrRequest(chunks[0], model, language, timestamp_granularity)
            if reusable:
                result = normalize_dashscope_response(
                    read_json(reusable) or {}, request, reusable, provider.name
                )
            else:
                result = await provider.transcribe_stream(
                    audio_path,
                    model=model,
                    language=language,
                    paths=attempt_paths,
                    cancel_check=cancelled,
                )
            results.append(result)
            _update_chunk_manifest_status(paths.chunks / "manifest.json", 0, "COMPLETED", attempt)
            tracker.progress(1.0, "Fun-ASR 连续音频流识别完成")
        for index, chunk in enumerate(chunks):
            if subtitle_mode or continuous_stream:
                break
            assert provider is not None
            request = AsrRequest(
                chunk=chunk,
                model=model,
                language=language,
                timestamp_granularity=timestamp_granularity,
                request_id=f"task-{task_id}-attempt-{attempt}-chunk-{chunk.index}",
            )
            reusable = _find_reusable_asr_response(paths.asr_raw, attempt, chunk.index)
            if reusable:
                payload = read_json(reusable)
                result = normalize_asr_response(payload or {}, request, reusable, provider.name)
            else:
                result = await provider.transcribe(request, attempt_paths, cancel_check=cancelled)
            result, quality = await recover_repetition(
                result, request, attempt_paths, provider, ffmpeg_executable,
                cancelled, tracker.progress,
            )
            quality_diagnostics.extend(quality)
            results.append(result)
            _update_chunk_manifest_status(
                paths.chunks / "manifest.json", chunk.index, "COMPLETED", attempt
            )
            tracker.progress(
                (index + 1) / len(chunks),
                f"ASR 已完成 {index + 1}/{len(chunks)} 个分块"
                + ("（未检测到语音）" if not result.segments else ""),
            )
        no_speech_chunks = sum(not item.segments for item in results)
        tracker.complete(
            message=(
                f"链接字幕导入完成，共 {len(results[0].segments)} 条"
                if subtitle_mode
                else f"ASR 分块识别完成，共 {len(results)} 块"
                + (f"，其中 {no_speech_chunks} 块未检测到语音" if no_speech_chunks else "")
            ),
            output_artifacts=[result.raw_response_reference for result in results],
        )
        await _release_gateway_safely(
            asr_gateway,
            paths=paths,
            workspace=workspace,
        )

        tracker.start(
            "SUBTITLE_NORMALIZE" if subtitle_mode else "ASR_COMBINE",
            message=(
                "正在规范化字幕并保留原始时间轴"
                if subtitle_mode
                else "正在映射全局时间轴并合并结果"
            ),
        )
        merge_diagnostics: list[dict] = list(quality_diagnostics)
        segments = combine_asr_results(results, chunks, diagnostics=merge_diagnostics)
        artifacts = save_transcript_artifacts(
            paths,
            segments,
            provider=provider_name,
            model=model,
            language=next((item.language for item in results if item.language), None),
            chunk_count=len(chunks),
            merge_diagnostics=merge_diagnostics,
            provider_responses=[item.raw_response_reference for item in results],
        )
        tracker.complete(
            message=f"已按原媒体时间轴合并 {len(segments)} 个分段",
            output_artifacts=list(artifacts.values()),
        )

        tracker.start(
            "SUBTITLE_VALIDATE" if subtitle_mode else "ASR_VALIDATE",
            message=(
                "正在验证导入字幕的正文与时间顺序" if subtitle_mode else "正在验证标准化转写结果"
            ),
            input_artifacts=[artifacts["normalized"]],
        )
        validate_segments(segments)
        ocr_enabled = bool(snapshot.get("processing", {}).get("ocr_enabled"))
        if not ocr_enabled:
            tracker.complete(
                message="标准化 ASR 结果有效；任务快照未启用 OCR",
                output_artifacts=[artifacts["normalized"], artifacts["preview"]],
            )
            tracker.start(
                "FUSION_BUILD",
                message="正在构建仅含 ASR 来源的统一时间线",
                input_artifacts=[artifacts["normalized"]],
            )
            asr_payload = read_json(Path(artifacts["normalized"]))
            if asr_payload is None:
                raise PipelineError("FUSION_INPUT_INVALID", "无法读取标准化 ASR 产物")
            disabled_ocr_path = paths.ocr / "disabled_timeline.json"
            disabled_frames_path = paths.frames / "disabled_manifest.json"
            write_json(
                disabled_ocr_path,
                {"schema_version": 1, "event_count": 0, "events": []},
            )
            write_json(
                disabled_frames_path,
                {
                    "schema_version": 1,
                    "candidate_count": 0,
                    "kept_count": 0,
                    "frames": [],
                },
            )
            fusion_payload = build_fusion_timeline(
                asr_payload,
                {"events": []},
                {"frames": []},
                media_duration=media_info.duration,
                association_window_seconds=float(processing.get("fusion_window_seconds", 8.0)),
            )
            fusion_artifacts = save_fusion_artifacts(
                paths,
                fusion_payload,
                asr_path=artifacts["normalized"],
                ocr_path=str(disabled_ocr_path),
                frames_path=str(disabled_frames_path),
            )
            tracker.complete(
                message=f"ASR-only 时间线包含 {fusion_payload['event_count']} 个事件",
                output_artifacts=list(fusion_artifacts.values()),
            )
            tracker.start(
                "FUSION_VALIDATE",
                message="正在验证 ASR-only 时间线与来源引用",
                input_artifacts=[fusion_artifacts["timeline"]],
            )
            with SessionLocal() as session:
                db_task = session.get(Task, task_id)
                if db_task:
                    db_task.fusion_timeline_path = fusion_artifacts["timeline"]
                    session.commit()
            tracker.complete(
                message="ASR-only 结构化融合时间线有效",
                output_artifacts=[fusion_artifacts["timeline"]],
            )
            await _run_document_pipeline(
                task_id,
                attempt=attempt,
                tracker=tracker,
                paths=paths,
                snapshot=snapshot,
                acquisition=acquisition,
                media_info=media_info,
                transcript_artifacts=artifacts,
                fusion_payload=fusion_payload,
                fusion_artifacts=fusion_artifacts,
                cancelled=cancelled,
            )
            return
        tracker.complete(
            message="标准化 ASR 结果有效，继续执行 OCR 分支",
            output_artifacts=[artifacts["normalized"], artifacts["preview"]],
        )
        if not media_info.has_video or media_info.duration is None:
            raise PipelineError(
                "NO_VIDEO_STREAM",
                "任务启用了 OCR，但媒体中没有可用视频流或可靠时长",
            )
        frame_config = FrameExtractionConfig(
            strategy=str(processing.get("frame_sampling_strategy") or "hybrid"),
            interval_seconds=float(processing.get("ocr_frame_interval_seconds", 15.0)),
            scene_change_threshold=float(processing.get("scene_change_threshold", 0.35)),
            scene_min_gap_seconds=float(processing.get("scene_min_gap_seconds", 1.5)),
            max_candidate_frames=int(processing.get("max_candidate_frames", 240)),
            normalized_max_width=int(processing.get("frame_normalized_max_width", 1600)),
            perceptual_hamming_threshold=int(
                processing.get("frame_similarity_hamming_threshold", 4)
            ),
            visual_difference_threshold=float(
                processing.get("frame_similarity_difference_threshold", 0.025)
            ),
            transition_burst_seconds=float(processing.get("frame_transition_burst_seconds", 3.0)),
        )
        tracker.start(
            "FRAME_EXTRACT",
            message="正在按媒体时间轴抽取固定间隔与画面变化候选帧",
            input_artifacts=[acquisition.local_media_path],
            log_path=str(paths.logs / "ffmpeg_frames.stderr.log"),
        )
        frame_result = await VideoFrameExtractor(ffmpeg_executable).extract(
            Path(acquisition.local_media_path),
            duration=media_info.duration,
            paths=paths,
            config=frame_config,
            cancel_check=cancelled,
            progress=tracker.progress,
        )
        with SessionLocal() as session:
            db_task = session.get(Task, task_id)
            if db_task:
                db_task.frames_manifest_path = frame_result.manifest_path
                session.commit()
        tracker.complete(
            message=f"抽取候选帧 {len(frame_result.records)} 个",
            output_artifacts=[frame_result.manifest_path],
        )

        tracker.start(
            "FRAME_DEDUP",
            message="正在验证画面变化与感知相似度去重决策",
            input_artifacts=[frame_result.manifest_path],
        )
        if not frame_result.kept:
            raise PipelineError("OCR_NO_FRAMES", "候选帧去重后没有可用于 OCR 的画面")
        timestamps = [item.media_timestamp for item in frame_result.records]
        if timestamps != sorted(timestamps):
            raise PipelineError("FRAME_TIMESTAMP_INVALID", "候选帧时间戳顺序不稳定")
        tracker.progress(
            1.0,
            f"保留 {len(frame_result.kept)} 帧，去重 {frame_result.dropped_count} 帧",
        )
        tracker.complete(
            message=f"画面去重完成：保留 {len(frame_result.kept)}，"
            f"丢弃 {frame_result.dropped_count}",
            output_artifacts=[item.normalized_image_path for item in frame_result.kept],
        )

        if not ocr_config:
            raise PipelineError("OCR_CONFIG_INVALID", "任务快照中没有 OCR Gateway 配置")
        tracker.start(
            "OCR_RECOGNIZE",
            message="正在通过独立 OCR Gateway 识别保留帧",
            input_artifacts=[item.normalized_image_path for item in frame_result.kept],
        )
        if isinstance(ocr_gateway, dict):
            started = await ensure_managed_gateway(ocr_gateway, log_dir=paths.logs)
            if started:
                tracker.progress(None, "本地 OCR Gateway 已按需启动，正在识别画面")
        ocr_run = await recognize_retained_frames(
            frame_result,
            ocr_config=ocr_config,
            attempt=attempt,
            paths=paths,
            cancel_check=cancelled,
            progress=tracker.progress,
        )
        await _release_gateway_safely(
            ocr_gateway,
            paths=paths,
            workspace=workspace,
        )
        tracker.complete(
            message=f"OCR 完成 {ocr_run.processed_count} 帧，复用 {ocr_run.reused_count} 帧",
            output_artifacts=[
                ocr_run.raw_index_path,
                ocr_run.normalized_path,
                ocr_run.preview_path,
            ],
        )

        tracker.start(
            "OCR_TIMELINE",
            message="正在按图像、文本、空间位置和时间建立 OCR 稳定事件",
            input_artifacts=[ocr_run.normalized_path, frame_result.manifest_path],
        )
        ocr_timeline = build_ocr_timeline(
            ocr_run.results,
            frame_result,
            text_similarity_threshold=float(processing.get("ocr_text_similarity_threshold", 0.88)),
            incremental_similarity_threshold=float(
                processing.get("ocr_incremental_similarity_threshold", 0.55)
            ),
            max_event_gap_seconds=float(processing.get("ocr_event_gap_seconds", 20.0)),
        )
        ocr_timeline_path = save_ocr_timeline(paths, ocr_timeline)
        with SessionLocal() as session:
            db_task = session.get(Task, task_id)
            if db_task:
                db_task.ocr_timeline_path = ocr_timeline_path
                session.commit()
        tracker.progress(1.0, f"生成 {ocr_timeline['event_count']} 个 OCR 事件")
        tracker.complete(
            message=f"OCR 时间线完成，合并 "
            f"{ocr_timeline['merged_observation_count']} 个稳定重复观察",
            output_artifacts=[ocr_timeline_path],
        )

        tracker.start(
            "FUSION_BUILD",
            message="正在保留来源差异并关联临近 ASR/OCR/帧事件",
            input_artifacts=[
                artifacts["normalized"],
                ocr_timeline_path,
                frame_result.manifest_path,
            ],
        )
        asr_payload = read_json(Path(artifacts["normalized"]))
        frame_payload = read_json(Path(frame_result.manifest_path))
        if asr_payload is None or frame_payload is None:
            raise PipelineError("FUSION_INPUT_INVALID", "无法读取融合输入产物")
        fusion_payload = build_fusion_timeline(
            asr_payload,
            ocr_timeline,
            frame_payload,
            media_duration=media_info.duration,
            association_window_seconds=float(processing.get("fusion_window_seconds", 8.0)),
        )
        fusion_artifacts = save_fusion_artifacts(
            paths,
            fusion_payload,
            asr_path=artifacts["normalized"],
            ocr_path=ocr_timeline_path,
            frames_path=frame_result.manifest_path,
        )
        tracker.progress(1.0, f"统一时间线包含 {fusion_payload['event_count']} 个事件")
        tracker.complete(
            message="ASR、OCR 与帧事件已按媒体时间排序并建立关联",
            output_artifacts=list(fusion_artifacts.values()),
        )

        tracker.start(
            "FUSION_VALIDATE",
            message="正在验证融合时间、来源引用和产物完整性",
            input_artifacts=[fusion_artifacts["timeline"]],
        )
        with SessionLocal() as session:
            db_task = session.get(Task, task_id)
            if db_task:
                db_task.fusion_timeline_path = fusion_artifacts["timeline"]
                session.commit()
        tracker.complete(
            message="OCR 与 ASR/OCR 结构化融合链路完成",
            output_artifacts=[
                fusion_artifacts["timeline"],
                fusion_artifacts["preview"],
            ],
        )
        await _run_document_pipeline(
            task_id,
            attempt=attempt,
            tracker=tracker,
            paths=paths,
            snapshot=snapshot,
            acquisition=acquisition,
            media_info=media_info,
            transcript_artifacts=artifacts,
            fusion_payload=fusion_payload,
            fusion_artifacts=fusion_artifacts,
            cancelled=cancelled,
            frames_manifest_path=frame_result.manifest_path,
            ocr_timeline_path=ocr_timeline_path,
        )
    except PipelineError as exc:
        if not exc.stage:
            exc.stage = tracker.stage
        status = (
            "CANCELLED"
            if exc.code == "PROCESS_CANCELLED"
            else ("INTERRUPTED" if exc.code == "backend_shutdown" else "FAILED")
        )
        if status in {"CANCELLED", "INTERRUPTED"}:
            with SessionLocal() as session:
                stopped_task = session.get(Task, task_id)
                if stopped_task and stopped_task.error_code == "pause_requested":
                    status = "PAUSED"
                    exc = PipelineError("download_paused", "下载已暂停，可继续下载", stage=exc.stage, retryable=True)
        tracker.fail(exc, status)
        _finish_task(task_id, status, exc)
    except OSError as exc:
        logger.exception("File or runtime operation failed for task %s at %s", task_id, tracker.stage)
        failure = PipelineError(
            "WORKSPACE_ERROR",
            "无法读写任务工作区",
            technical_detail=f"{type(exc).__name__}: {exc}",
            stage=tracker.stage,
            retryable=True,
        )
        tracker.fail(failure, "FAILED")
        _finish_task(task_id, "FAILED", failure)
    except Exception as exc:
        logger.exception("Unexpected real Pipeline failure for task %s", task_id)
        failure = PipelineError(
            "pipeline_error",
            "处理过程中发生未预期错误",
            technical_detail=f"{type(exc).__name__}: {exc}",
            stage=tracker.stage,
        )
        tracker.fail(failure, "FAILED")
        _finish_task(task_id, "FAILED", failure)
    finally:
        if admitted:
            try:
                await _release_gateway_safely(cleanup_asr_gateway, paths=paths, workspace=workspace)
                await _release_gateway_safely(cleanup_ocr_gateway, paths=paths, workspace=workspace)
            finally:
                processing_admission.release()



async def _release_gateway_safely(
    gateway: dict | None,
    *,
    paths: WorkspacePaths,
    workspace: Path,
) -> None:
    try:
        released = await release_managed_gateway(gateway, log_dir=paths.logs)
    except PipelineError as exc:
        append_task_log(
            workspace,
            f"Managed Gateway cleanup warning [{exc.code}]: {exc.user_message}; "
            f"technical={exc.technical_detail or '-'}",
        )
        return
    if released:
        append_task_log(workspace, "Managed Gateway process stopped; model memory released")


async def _run_document_pipeline(
    task_id: int,
    *,
    attempt: int,
    tracker: StageTracker,
    paths: WorkspacePaths,
    snapshot: dict,
    acquisition: MediaAcquisitionResult,
    media_info: MediaInfo,
    transcript_artifacts: dict[str, str],
    fusion_payload: dict,
    fusion_artifacts: dict[str, str],
    cancelled,
    frames_manifest_path: str | None = None,
    ocr_timeline_path: str | None = None,
) -> None:
    processing = snapshot.get("processing")
    if not isinstance(processing, dict):
        processing = {}
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        if not task:
            raise PipelineError("WORKSPACE_ERROR", "任务已不存在")
        title = task.title

    original_document_path = paths.output / "document.original.json"
    tracker.start(
        "DOCUMENT_BUILD",
        message="正在从 ASR、OCR、帧和媒体元数据构建结构化文档",
        input_artifacts=[
            transcript_artifacts["normalized"],
            fusion_artifacts["timeline"],
        ],
    )
    document = build_document(
        fusion_payload,
        title=title,
        source=acquisition.original_input,
        source_type=acquisition.source_type,
        media_info=media_info.to_dict(),
        models=snapshot.get("models") or {},
        processing=processing,
        artifact_references={
            "transcript": transcript_artifacts["normalized"],
            "fusion_timeline": fusion_artifacts["timeline"],
            **({"frames_manifest": frames_manifest_path} if frames_manifest_path else {}),
            **({"ocr_timeline": ocr_timeline_path} if ocr_timeline_path else {}),
        },
        document_id=f"task-{task_id:06d}-attempt-{attempt:04d}",
        image_min_gap_seconds=float(processing.get("image_min_gap_seconds", 8.0)),
    )
    write_json(original_document_path, document.model_dump(mode="json"))
    tracker.progress(
        1.0,
        f"结构化文档包含 {len(document.sections)} 节、{len(document.all_blocks())} 个块",
    )
    tracker.complete(
        message="结构化文档原始版本已生成，所有块均保留来源引用",
        output_artifacts=[str(original_document_path)],
    )

    tracker.start(
        "TEXT_EDIT",
        message="正在把完整正文作为单次请求执行忠实文章整理",
        input_artifacts=[str(original_document_path)],
    )
    text_config = snapshot.get("text_processing")
    if not isinstance(text_config, dict):
        text_config = {}
    edit_enabled = bool(text_config.get("enabled", processing.get("text_edit_enabled", False)))
    edit_raw_path: Path | None = None
    if edit_enabled:
        base_url = str(text_config.get("base_url") or "").strip()
        model = str(text_config.get("model") or "").strip()
        secret_env_name = str(text_config.get("secret_env_name") or "")
        model_config_id = text_config.get("model_config_id")
        try:
            api_key = (
                resolve_model_credential(int(model_config_id))
                if model_config_id is not None
                else os.getenv(secret_env_name or "ONEAPI_API_KEY", "").strip()
            )
        except (SecretStorageError, TypeError, ValueError) as exc:
            raise PipelineError(
                "TEXT_GATEWAY_SECRET_MISSING",
                "无法读取 LLM 密钥",
                technical_detail=str(exc),
            ) from exc
        if not base_url or not model:
            raise PipelineError(
                "TEXT_CONFIG_INVALID",
                "任务快照启用了文本整理，但缺少 Gateway Base URL 或模型",
            )
        if text_config.get("secret_source") != "NONE" and not api_key:
            raise PipelineError(
                "TEXT_GATEWAY_SECRET_MISSING",
                (
                    f"缺少 LLM 密钥环境变量 {secret_env_name}"
                    if secret_env_name
                    else "LLM 密钥未配置"
                ),
            )
        edit_raw_path = paths.output / "text_edit" / f"attempt_{attempt:04d}_provider_raw.json"
        text_timeout_seconds = max(
            get_settings().text_request_timeout_seconds,
            float(text_config.get("timeout_seconds") or 0.0),
        )
        document, edit_run = await FaithfulTextEditor(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_seconds=text_timeout_seconds,
        ).edit(
            document,
            raw_path=edit_raw_path,
            minimum_length_ratio=float(text_config.get("minimum_length_ratio", 0.72)),
            formula_symbol_ratio=float(text_config.get("formula_symbol_ratio", 0.8)),
            cancel_check=cancelled,
        )
        edit_run["provider"] = str(text_config.get("provider") or "oneapi-openai-compatible")
        edit_run["timeout_seconds"] = text_timeout_seconds
    else:
        document = build_full_article_document(document)
        edit_run = {
            "schema_version": 1,
            "provider": "none",
            "model": None,
            "prompt_version": str(
                text_config.get("prompt_version")
                or processing.get("prompt_version")
                or PROMPT_VERSION
            ),
            "enabled": False,
            "accepted": True,
            "fallback_used": False,
            "reason": "no_model_mode",
            "mode": "full_article",
            "elapsed_seconds": 0.0,
            "block_runs": [],
        }
    document.edit_metadata = edit_run
    report = validate_document_faithfulness(
        document,
        minimum_length_ratio=float(text_config.get("minimum_length_ratio", 0.72)),
        formula_symbol_ratio=float(text_config.get("formula_symbol_ratio", 0.8)),
    )
    if not report.accepted:
        raise PipelineError(
            "DOCUMENT_FAITHFULNESS_FAILED",
            "文档忠实性自动检查失败",
            technical_detail="; ".join(
                f"{item.code}:{item.block_id or '-'}" for item in report.issues
            ),
        )
    document_path = paths.output / "document.json"
    validation_path = paths.output / "text_edit" / (f"attempt_{attempt:04d}_validation.json")
    write_json(document_path, document.model_dump(mode="json"))
    write_json(
        validation_path,
        {
            "schema_version": 1,
            "edit_run": edit_run,
            "faithfulness": {
                "accepted": report.accepted,
                "metrics": report.metrics,
                "issues": [
                    {
                        "code": item.code,
                        "message": item.message,
                        "block_id": item.block_id,
                    }
                    for item in report.issues
                ],
            },
        },
    )
    _record_document_and_edit(
        task_id,
        attempt,
        document,
        document_path,
        validation_path,
        edit_raw_path,
        edit_run,
    )
    if edit_enabled and edit_run.get("accepted"):
        edit_message = "完整文章整理已通过忠实性校验"
    elif edit_enabled:
        reason = str(edit_run.get("reason") or "未知原因").strip()
        edit_message = f"完整文章整理未被接受，已回退到连续原文文章：{reason[:300]}"
    else:
        edit_message = "未启用文本模型，已生成连续原文文章"
    tracker.complete(
        message=edit_message,
        output_artifacts=[
            str(document_path),
            str(validation_path),
            *([str(edit_raw_path)] if edit_raw_path else []),
        ],
    )

    if not edit_enabled and processing.get("manual_review_enabled"):
        from app.services.manual_review import review_seed_path

        seed_path = review_seed_path(paths.root, attempt)
        write_json(seed_path, {
            "document": document.model_dump(mode="json"),
            "context": {
                "transcript_artifacts": transcript_artifacts,
                "fusion_payload": fusion_payload, "fusion_artifacts": fusion_artifacts,
                "frames_manifest_path": frames_manifest_path,
                "ocr_timeline_path": ocr_timeline_path,
            },
        })
        tracker.start("MANUAL_REVIEW", message="初稿已生成，等待用户确认或提交修改稿",
                      input_artifacts=[str(seed_path)])
        with SessionLocal() as session:
            result = session.execute(update(Task).where(
                Task.id == task_id, Task.status == "PROCESSING", Task.cancel_requested.is_(False),
                Task.deleted_at.is_(None), Task.attempt == attempt,
            ).values(status="WAITING_REVIEW", current_stage="MANUAL_REVIEW", progress=94,
                     transcript_path=transcript_artifacts["normalized"],
                     fusion_timeline_path=fusion_artifacts["timeline"],
                     frames_manifest_path=frames_manifest_path, ocr_timeline_path=ocr_timeline_path))
            if result.rowcount != 1:
                session.rollback()
                raise PipelineCancelled(stage="MANUAL_REVIEW")
            run = _current_stage(session, task_id, attempt, "MANUAL_REVIEW")
            if run:
                run.status = "WAITING_REVIEW"
            session.commit()
        write_artifact_index(paths.root)
        tracker._write_state("待人工校对：可提交修改稿，或直接使用初稿完成")
        return

    await _render_document_outputs(
        task_id, attempt=attempt, tracker=tracker, paths=paths, snapshot=snapshot,
        document=document, document_path=document_path,
        transcript_artifacts=transcript_artifacts, fusion_payload=fusion_payload,
        fusion_artifacts=fusion_artifacts, cancelled=cancelled,
        frames_manifest_path=frames_manifest_path, ocr_timeline_path=ocr_timeline_path,
    )


async def _resume_manual_review(task_id, attempt, tracker, paths, snapshot, submission, cancelled):
    from app.services.tasks import TaskService

    with SessionLocal() as session:
        relative = Path(submission).resolve().relative_to(paths.root.resolve()).as_posix()
        submission_path = TaskService(session).artifact_path(task_id, relative)
    payload = read_json(submission_path)
    if not isinstance(payload, dict):
        raise PipelineError("MANUAL_REVIEW_INVALID", "已确认稿件缺失或损坏")
    document = Document.model_validate(payload["document"])
    # A retry may use a new attempt; its immutable decision still references the same source.
    with SessionLocal() as session:
        run = _current_stage(session, task_id, attempt, "MANUAL_REVIEW")
        if run is None:
            run = TaskStageRun(task_id=task_id, attempt=attempt, stage="MANUAL_REVIEW",
                               started_at=utcnow(), input_artifacts=[str(submission_path)])
            session.add(run)
        run.status = "COMPLETED"
        run.progress = 100
        run.finished_at = utcnow()
        run.message = "用户已确认稿件，继续导出，无需重新转写"
        session.commit()
    document_path = paths.output / "document.json"
    validation_path = paths.output / "text_edit" / f"attempt_{attempt:04d}_validation.json"
    write_json(document_path, document.model_dump(mode="json"))
    write_json(validation_path, {"edit_run": document.edit_metadata,
                                 "faithfulness": payload["faithfulness"]})
    _record_document_and_edit(task_id, attempt, document, document_path,
                              validation_path, submission_path, document.edit_metadata)
    await _render_document_outputs(
        task_id, attempt=attempt, tracker=tracker, paths=paths, snapshot=snapshot,
        document=document, document_path=document_path, cancelled=cancelled,
        **payload["context"],
    )


async def _render_document_outputs(
    task_id, *, attempt, tracker, paths, snapshot, document, document_path,
    transcript_artifacts, fusion_payload, fusion_artifacts, cancelled,
    frames_manifest_path=None, ocr_timeline_path=None,
):
    source_sidecar = {
        "schema_version": 1,
        "document_id": document.document_id,
        "source_references": [
            reference.model_dump(mode="json")
            for block in document.all_blocks()
            for reference in block.source_references
        ],
    }
    sidecars = {
        "timeline.json": fusion_payload,
        "sources.json": source_sidecar,
    }
    additional_files: dict[str, Path] = {}
    export_snapshot = _export_snapshot(snapshot)
    if export_snapshot.copy_transcript:
        additional_files["transcript.normalized.json"] = Path(transcript_artifacts["normalized"])

    tracker.start(
        "MARKDOWN_RENDER",
        message="正在生成工作区 Markdown 和 Word 并复制附件",
        input_artifacts=[str(document_path)],
    )
    subtitle_note = ""
    if export_snapshot.copy_subtitles:
        srt = Path(transcript_artifacts.get("srt") or paths.asr / "raw.srt")
        if srt.is_file() and srt.stat().st_size:
            additional_files["subtitles.srt"] = srt
            subtitle_note = "，已附 SRT 字幕"
            if (snapshot.get("download_options") or {}).get("clean_subtitles"):
                tracker.progress(None, "正在本地清洗字幕")
                try:
                    additional_files["subtitles.清洗.txt"] = await clean_subtitle(srt, paths.intermediate)
                    subtitle_note += "和 TXT 清洗稿"
                except (OSError, ValueError) as exc:
                    subtitle_note += f"。字幕清洗失败，已保留 SRT。{exc}"
        else:
            subtitle_note = "。没有带时间轴的字幕，已跳过字幕导出"
    workspace_config = export_snapshot.model_copy(
        update={
            "vault_path": str(paths.output),
            "inbox_relative_path": ".",
            "conflict_policy": "overwrite",
            "keep_json_sidecar": True,
        }
    )
    workspace_result = export_document_bundle(
        document,
        workspace_config,
        sidecars=sidecars,
        additional_files=additional_files,
        cancel_check=cancelled,
    )
    _validate_rendered_markdown(Path(workspace_result.markdown_path), document)
    _record_export(
        task_id,
        attempt,
        "WORKSPACE",
        "COMPLETED",
        workspace_config,
        workspace_result,
    )
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        if task:
            task.markdown_path = workspace_result.markdown_path
            session.commit()
    tracker.complete(
        message=f"工作区 Markdown 和 Word 已生成，包含 {workspace_result.image_count} 张图片",
        output_artifacts=[
            workspace_result.markdown_path,
            workspace_result.word_path,
            *(
                [workspace_result.attachment_directory]
                if workspace_result.attachment_directory
                else []
            ),
            *([workspace_result.data_directory] if workspace_result.data_directory else []),
        ],
    )

    tracker.start(
        "OBSIDIAN_EXPORT",
        message="正在原子导出 Markdown、Word、附件和追溯 sidecar",
        input_artifacts=[workspace_result.markdown_path, workspace_result.word_path],
    )
    try:
        export_result = export_document_bundle(
            document,
            export_snapshot,
            sidecars=sidecars,
            additional_files=additional_files,
            cancel_check=cancelled,
        )
    except PipelineError as exc:
        _record_export(
            task_id,
            attempt,
            "OBSIDIAN",
            "FAILED",
            export_snapshot,
            error_message=exc.user_message,
        )
        raise
    _record_export(
        task_id,
        attempt,
        "OBSIDIAN",
        "COMPLETED",
        export_snapshot,
        export_result,
    )
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        if task:
            task.export_path = export_result.markdown_path
            session.commit()
    tracker.complete(
        message=(
            f"Markdown 和 Word 导出完成：图片 {export_result.image_count}，"
            f"sidecar/原始产物 {export_result.sidecar_count}{subtitle_note}"
        ),
        output_artifacts=[
            export_result.markdown_path,
            export_result.word_path,
            *([export_result.attachment_directory] if export_result.attachment_directory else []),
            *([export_result.data_directory] if export_result.data_directory else []),
        ],
    )

    tracker.start(
        "FINALIZE",
        message="正在更新任务索引并完成可恢复状态",
        input_artifacts=[
            document_path.as_posix(),
            workspace_result.markdown_path,
            export_result.markdown_path,
            workspace_result.word_path,
            export_result.word_path,
        ],
    )
    artifact_index = write_artifact_index(paths.root)
    tracker.complete(
        message="完整转换与 Obsidian 导出链路完成",
        output_artifacts=[str(artifact_index)],
    )
    _complete_task(
        task_id,
        export_result.markdown_path,
        transcript_artifacts["normalized"],
        artifact_index,
        frames_manifest_path=frames_manifest_path,
        ocr_timeline_path=ocr_timeline_path,
        fusion_timeline_path=fusion_artifacts["timeline"],
        document_path=str(document_path),
        markdown_path=workspace_result.markdown_path,
        export_path=export_result.markdown_path,
    )


def _export_snapshot(snapshot: dict) -> ExportConfig:
    raw = snapshot.get("export")
    if isinstance(raw, dict):
        config = ExportConfig.model_validate(raw)
    else:
        inbox = Path(snapshot["paths"]["inbox"]).resolve()
        config = ExportConfig(vault_path=str(inbox.parent), inbox_relative_path=inbox.name)
    # Keep the remembered root unchanged. The entire document bundle moves
    # together so image links remain relative to its Markdown file.
    vault = Path(config.vault_path)
    directory = export_directory(vault / config.inbox_relative_path, "DOCUMENT")
    return config.model_copy(update={"inbox_relative_path": directory.relative_to(vault).as_posix()})


def _record_document_and_edit(
    task_id: int,
    attempt: int,
    document: Document,
    document_path: Path,
    validation_path: Path,
    edit_raw_path: Path | None,
    edit_run: dict,
) -> None:
    with SessionLocal() as session:
        artifact = session.scalar(select(DocumentArtifact).where(
            DocumentArtifact.task_id == task_id, DocumentArtifact.attempt == attempt))
        if artifact is None:
            artifact = DocumentArtifact(task_id=task_id, attempt=attempt)
            session.add(artifact)
        artifact.schema_version = document.schema_version
        artifact.document_path = str(document_path)
        artifact.block_count = len(document.all_blocks())
        artifact.source_reference_count = len(document.source_ids())
        edit = session.scalar(select(TextEditRun).where(
            TextEditRun.task_id == task_id, TextEditRun.attempt == attempt))
        if edit is None:
            edit = TextEditRun(task_id=task_id, attempt=attempt)
            session.add(edit)
        edit.provider = str(edit_run.get("provider") or "none")
        edit.model = str(edit_run["model"]) if edit_run.get("model") is not None else None
        edit.prompt_version = str(edit_run.get("prompt_version") or PROMPT_VERSION)
        edit.accepted = bool(edit_run.get("accepted"))
        edit.fallback_used = bool(edit_run.get("fallback_used"))
        edit.raw_response_path = str(edit_raw_path) if edit_raw_path else None
        edit.validation_path = str(validation_path)
        edit.elapsed_seconds = float(edit_run.get("elapsed_seconds") or 0.0)
        task = session.get(Task, task_id)
        if task:
            task.document_path = str(document_path)
        session.commit()


def _record_export(
    task_id: int,
    attempt: int,
    target_type: str,
    status: str,
    config: ExportConfig,
    result: ExportResult | None = None,
    *,
    error_message: str | None = None,
) -> None:
    with SessionLocal() as session:
        session.add(
            MarkdownExport(
                task_id=task_id,
                attempt=attempt,
                target_type=target_type,
                status=status,
                markdown_path=result.markdown_path if result else None,
                attachment_directory=(result.attachment_directory if result else None),
                data_directory=result.data_directory if result else None,
                config_json={**config.model_dump(mode="json"),
                             **({"word_path": result.word_path} if result else {})},
                image_count=result.image_count if result else 0,
                sidecar_count=result.sidecar_count if result else 0,
                error_message=error_message,
            )
        )
        session.commit()


def _validate_rendered_markdown(path: Path, document: Document) -> None:
    try:
        markdown = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PipelineError(
            "MARKDOWN_READ_FAILED",
            "无法读取已渲染 Markdown",
            technical_detail=str(exc),
        ) from exc
    if not markdown.startswith("---\n") or "\n---\n" not in markdown[4:]:
        raise PipelineError("MARKDOWN_INVALID", "Markdown YAML frontmatter 不完整")
    transcript_text = [
        block.display_text for block in document.all_blocks() if block.block_type == "transcript"
    ]
    if not transcript_text or not all(text in markdown for text in transcript_text):
        raise PipelineError("MARKDOWN_TRANSCRIPT_LOST", "Markdown 未完整保留转写正文")
    for block in document.all_blocks():
        if block.block_type == "image" and block.image_source_path:
            if block.image_alt and block.image_alt not in markdown:
                raise PipelineError("MARKDOWN_IMAGE_LOST", "Markdown 缺少应插入的相关画面")


def _current_stage(session, task_id: int, attempt: int, stage: str) -> TaskStageRun | None:
    return session.scalar(
        select(TaskStageRun).where(
            TaskStageRun.task_id == task_id,
            TaskStageRun.attempt == attempt,
            TaskStageRun.stage == stage,
        )
    )


def _complete_task(
    task_id: int,
    output_path: str,
    transcript_path: str | None,
    index_path: Path,
    *,
    frames_manifest_path: str | None = None,
    ocr_timeline_path: str | None = None,
    fusion_timeline_path: str | None = None,
    document_path: str | None = None,
    markdown_path: str | None = None,
    export_path: str | None = None,
) -> None:
    with SessionLocal() as session:
        result = session.execute(
            update(Task)
            .where(
                Task.id == task_id, Task.status == "PROCESSING", Task.cancel_requested.is_(False)
            )
            .values(
                status="COMPLETED",
                current_stage="COMPLETED",
                progress=100,
                completed_at=utcnow(),
                output_path=output_path,
                transcript_path=transcript_path,
                frames_manifest_path=frames_manifest_path,
                ocr_timeline_path=ocr_timeline_path,
                fusion_timeline_path=fusion_timeline_path,
                document_path=document_path,
                markdown_path=markdown_path,
                export_path=export_path,
                artifacts_index_path=str(index_path),
                error_code=None,
                error_message=None,
            )
        )
        session.commit()
        if result.rowcount != 1:
            raise PipelineCancelled(stage="FINALIZE")


def _finish_task(task_id: int, status: str, error: PipelineError) -> None:
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        if not task:
            return
        task.status = status
        task.current_stage = status
        task.error_code = error.code
        task.error_message = error.user_message
        task.completed_at = utcnow()
        task.cancel_requested = False
        session.commit()
        workspace = Path(task.workspace_path)
        append_task_log(
            workspace,
            f"Real Pipeline {status.lower()} [{error.code}]: {error.user_message}; "
            f"technical={error.technical_detail or '-'}",
        )
        write_task_state(
            workspace,
            {
                "task_id": task.id,
                "status": status,
                "stage": status,
                "progress": task.progress,
                "error_code": error.code,
                "message": error.user_message,
            },
        )


def _load_acquisition(path: Path) -> MediaAcquisitionResult | None:
    payload = read_json(path)
    if not payload:
        return None
    try:
        return MediaAcquisitionResult(**payload)
    except TypeError:
        return None


def _load_media_info(path: Path) -> MediaInfo | None:
    payload = read_json(path)
    if not payload:
        return None
    try:
        audio = tuple(MediaStream(**item) for item in payload.get("audio_streams", []))
        video = tuple(MediaStream(**item) for item in payload.get("video_streams", []))
        return MediaInfo(
            container=payload.get("container"),
            duration=payload.get("duration"),
            has_audio=bool(payload.get("has_audio")),
            has_video=bool(payload.get("has_video")),
            selected_audio_stream=payload.get("selected_audio_stream"),
            audio_streams=audio,
            video_streams=video,
            raw_probe_path=str(payload.get("raw_probe_path", "")),
        )
    except (TypeError, ValueError):
        return None


def _load_chunks(
    path: Path,
    *,
    expected_chunk_seconds: float | None = None,
    expected_overlap_seconds: float | None = None,
) -> list[AudioChunk]:
    payload = read_json(path)
    if not payload or not isinstance(payload.get("chunks"), list):
        return []
    if (
        expected_chunk_seconds is not None
        and abs(float(payload.get("chunk_seconds", -1)) - expected_chunk_seconds) > 0.001
    ):
        return []
    if (
        expected_overlap_seconds is not None
        and abs(float(payload.get("overlap_seconds", -1)) - expected_overlap_seconds) > 0.001
    ):
        return []
    try:
        chunks: list[AudioChunk] = []
        for item in payload["chunks"]:
            if "chunk_index" in item:
                chunks.append(
                    AudioChunk(
                        index=int(item["chunk_index"]),
                        start_time=float(item["source_start_seconds"]),
                        end_time=float(item["source_end_seconds"]),
                        path=str(item["audio_path"]),
                        overlap_before_seconds=float(item.get("overlap_before_seconds", 0)),
                        overlap_after_seconds=float(item.get("overlap_after_seconds", 0)),
                        provider=item.get("provider"),
                        model=item.get("model"),
                        attempt=int(item.get("attempt", 1)),
                        status=str(item.get("status", "READY")),
                    )
                )
            else:
                chunks.append(AudioChunk(**item))
        return chunks
    except (TypeError, ValueError):
        return []


def _update_chunk_manifest_status(path: Path, chunk_index: int, status: str, attempt: int) -> None:
    payload = read_json(path)
    if not payload or not isinstance(payload.get("chunks"), list):
        return
    for item in payload["chunks"]:
        item_index = item.get("chunk_index", item.get("index"))
        if item_index == chunk_index:
            item["status"] = status
            item["attempt"] = attempt
            break
    write_json(path, payload)


def _find_reusable_asr_response(root: Path, attempt: int, chunk_index: int) -> Path | None:
    for previous in range(attempt - 1, 0, -1):
        candidate = root / f"attempt_{previous:04d}" / f"chunk_{chunk_index:04d}.json"
        if candidate.is_file():
            return candidate
    return None
