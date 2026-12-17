from __future__ import annotations

import hashlib
import math
from pathlib import Path
import shutil
import struct
import subprocess
import wave

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import PipelineCancelled, PipelineError
from app.db.session import SessionLocal
from app.models import Task
from app.pipeline.real import run_real_pipeline
from app.pipeline.downloads import _copy_unique
from app.providers.media import FfprobeProvider, MediaAcquisitionResult, MediaInfo, MediaStream, YtDlpSource
from app.providers.subtitles import (
    BilibiliSubtitleSource, SubtitleAcquisition, YtDlpSubtitleSource, _subtitle_tracks,
)
from app.schemas.api import TaskBatchCreate, TaskInput
from app.services.cache import clear_workspace_cache
from app.services.tasks import TaskService
from app.storage.workspace import WorkspacePaths, read_json, write_json


def new_task(tmp_path, mode, *, source="BV1xx411c7mD", source_type="URL", options=None):
    with SessionLocal() as session:
        created = TaskService(session).create_batch(TaskBatchCreate(
            inputs=[TaskInput(source=source, source_type=source_type)], output_mode=mode,
            download_options=options or {}, export_directory=str(tmp_path / "finished"),
            # Download tasks must ignore document model choices and defaults.
            asr_gateway_model_id=999999, ocr_gateway_model_id=999999, text_model_id=999999,
            config_overrides={"ocr_enabled": True, "text_edit_enabled": True, "embedded_subtitle_ocr_fallback": True},
        ))[0]
        task = session.get(Task, created.id)
        snapshot = task.snapshot.snapshot_json
        assert not any(snapshot["processing"][key] for key in (
            "ocr_enabled", "text_edit_enabled", "embedded_subtitle_ocr_fallback", "manual_review_enabled"))
        assert snapshot["asr"] is None and snapshot["ocr"] is None
        task.status = "PROCESSING"
        task.snapshot.snapshot_json = {**snapshot, "tools": {
            **snapshot["tools"], "ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe"),
        }}
        session.commit()
        return task.id, Path(task.workspace_path)


@pytest.mark.parametrize("mode,source_type", [("VIDEO", "LOCAL_FILE"), ("SUBTITLE", "LOCAL_FILE")])
def test_video_and_subtitle_downloads_require_url(mode, source_type):
    with pytest.raises(ValidationError):
        TaskBatchCreate(output_mode=mode, inputs=[TaskInput(source="C:/audio.wav", source_type=source_type)])


def test_download_options_reject_unknown_modes():
    with pytest.raises(ValidationError):
        TaskBatchCreate(output_mode="AUDIO", download_options={"audio_format": "exe"},
                        inputs=[TaskInput(source="BV1xx411c7mD", source_type="URL")])


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["srt", "vtt"])
async def test_subtitle_download_finishes_without_media_or_models(tmp_path, monkeypatch, extension):
    async def acquire(self, source, paths, **kwargs):
        assert self.languages == ("ja",) and self.policy == "manual_only"
        path = paths.source / "source.srt"
        path.write_text("1\n00:00:00,500 --> 00:00:02,000\n日本語字幕\n", encoding="utf-8")
        write_json(paths.metadata / "ytdlp.json", {"title": "字幕课程"})
        return SubtitleAcquisition(str(path), "ja", "manual", "srt", hashlib.sha256(path.read_bytes()).hexdigest(),
                                   path.stat().st_size, str(paths.metadata / "subtitle_acquisition.json"))

    monkeypatch.setattr(YtDlpSubtitleSource, "acquire", acquire)
    task_id, workspace = new_task(tmp_path, "SUBTITLE", options={
        "subtitle_format": extension, "subtitle_language": "ja", "subtitle_policy": "manual_only",
    })
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        assert task.status == "COMPLETED", task.error_message
        assert task.transcript_path is None and task.document_path is None
        assert {stage.stage for stage in task.stages} == {"INPUT_VALIDATE", "DOWNLOAD_ACQUIRE", "DOWNLOAD_CONVERT", "DOWNLOAD_EXPORT", "FINALIZE"}
        result = TaskService(session).get(task_id).download_result
        assert result["language"] == "ja" and result["cue_count"] == 1
        assert result["attachments"] == [] and not list((tmp_path / "finished").rglob("*.txt"))
        output = Path(task.output_path)
        assert output.suffix == "." + extension
        assert Path(task.export_path).parent == tmp_path / "finished" / "字幕"
        assert output.parent == workspace / "05_output"
        assert output.read_bytes() == Path(task.export_path).read_bytes()
        assert ("WEBVTT" in output.read_text(encoding="utf-8")) == (extension == "vtt")
        clear_workspace_cache(workspace)
        assert output.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["srt", "vtt"])
async def test_optional_text_export_preserves_timing_and_protected_content(tmp_path, monkeypatch, extension):
    original = tmp_path / "source.srt"
    contents = (
        "1\n00:00:00,000 --> 00:00:01,000\n今天我们一起\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\n学习。\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\n这一句重复。\n\n"
        "4\n00:00:03,000 --> 00:00:04,000\n这一句重复。\n\n"
        "5\n00:00:04,000 --> 00:00:05,000\nVideo2Doc 3.5.1，12.5%，a < b > c，x<y>z，E=mc²。\n"
    )
    original.write_bytes(contents.encode("utf-8"))

    async def acquire(self, source, paths, **kwargs):
        write_json(paths.metadata / "ytdlp.json", {"title": "清洗试验"})
        return SubtitleAcquisition(str(original), "zh", "manual", "srt", "sample",
                                   original.stat().st_size, str(paths.metadata / "subtitle_acquisition.json"))

    monkeypatch.setattr(YtDlpSubtitleSource, "acquire", acquire)
    task_id, workspace = new_task(tmp_path, "SUBTITLE", options={
        "subtitle_format": extension, "clean_subtitles": True,
    })
    folder = tmp_path / "finished" / "字幕"
    folder.mkdir(parents=True)
    existing = folder / f"清洗试验-{task_id}.清洗.txt"
    existing.write_bytes(b"mine")
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        service = TaskService(session)
        task = service.get(task_id)
        assert task.status == "COMPLETED", task.error_message
        assert task.snapshot.snapshot_json["download_options"]["clean_subtitles"] is True
        result = task.download_result
        assert not result["warnings"]
        timed = Path(result["export_path"])
        raw = timed.read_text(encoding="utf-8")
        assert timed.suffix == "." + extension and raw.count("-->") == 5
        assert raw.count("这一句重复。") == 2
        assert original.read_bytes() == contents.encode("utf-8")
        cleaned, = result["attachments"]
        text = Path(cleaned["export_path"])
        assert cleaned["cleaned"] and text.parent == folder and text.name.endswith(".清洗 (2).txt")
        assert (workspace / cleaned["artifact_path"]).read_bytes() == text.read_bytes()
        assert text.read_text(encoding="utf-8").strip() == (
            "今天我们一起学习。\n\n这一句重复。\n\nVideo2Doc 3.5.1，12.5%，a < b > c，x<y>z，E=mc²。"
        )
        assert existing.read_bytes() == b"mine"
        service.delete(task_id)
        assert timed.is_file() and text.is_file()
        service.purge(task_id)
        assert not timed.exists() and not text.exists()
        assert original.read_bytes() == contents.encode("utf-8")
        assert existing.read_bytes() == b"mine"


@pytest.mark.asyncio
async def test_failed_optional_cleanup_keeps_playable_download(tmp_path, monkeypatch):
    async def acquire(self, source, paths, **kwargs):
        path = paths.source / "source.srt"
        path.write_text("1\n00:00:00,500 --> 00:00:02,000\n正文\n", encoding="utf-8")
        return SubtitleAcquisition(str(path), "zh", "manual", "srt", "sample", path.stat().st_size, "")

    async def fail(*args):
        raise ValueError("未通过校验")

    monkeypatch.setattr(YtDlpSubtitleSource, "acquire", acquire)
    monkeypatch.setattr("app.pipeline.downloads.clean_subtitle", fail)
    task_id, _ = new_task(tmp_path, "SUBTITLE", options={"clean_subtitles": True})
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = TaskService(session).get(task_id)
        assert task.status == "COMPLETED" and Path(task.export_path).is_file()
        assert task.download_result["attachments"] == []
        assert "清洗失败" in task.download_result["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,folder,extension", [("COVER", "封面", "jpg"), ("DANMAKU", "弹幕", "xml")])
async def test_standalone_extras_share_category_and_keep_existing_files(tmp_path, monkeypatch, mode, folder, extension):
    async def fetch(kind, fmt, source, paths, *args):
        assert kind == mode
        path = paths.source / f"source.{extension}"
        path.write_bytes(b"new")
        return path, "示例"

    monkeypatch.setattr("app.pipeline.downloads.fetch_extra", fetch)
    task_id, _ = new_task(tmp_path, mode)
    directory = tmp_path / "finished" / folder
    directory.mkdir(parents=True)
    existing = directory / f"示例-{task_id}.{extension}"
    existing.write_bytes(b"existing")
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = TaskService(session).get(task_id)
        assert task.status == "COMPLETED", task.error_message
        export = Path(task.export_path)
        assert export == directory / f"示例-{task_id} (2).{extension}"
        assert task.download_result["filename"] == export.name
        assert existing.read_bytes() == b"existing" and export.read_bytes() == b"new"


@pytest.mark.asyncio
async def test_missing_subtitles_fail_without_asr_fallback(tmp_path, monkeypatch):
    async def unavailable(*args, **kwargs):
        raise PipelineError("SUBTITLE_NOT_FOUND", "没有匹配字幕")
    monkeypatch.setattr(YtDlpSubtitleSource, "acquire", unavailable)
    task_id, workspace = new_task(tmp_path, "SUBTITLE")
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        assert task.status == "FAILED" and task.error_code == "SUBTITLE_NOT_FOUND"
        assert not any(stage.stage.startswith("ASR") for stage in task.stages)
        assert not (workspace / "05_output/download.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["mp3", "m4a", "wav"])
async def test_actual_audio_export_preserves_stereo_sample_rate(tmp_path, extension):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg/ffprobe are required for the media integration test")
    source = tmp_path / "stereo.wav"
    with wave.open(str(source), "wb") as output:
        output.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
        output.writeframes(b"".join(struct.pack("<hh", int(6000 * math.sin(i * 0.06)), int(5000 * math.sin(i * 0.04)))
                                   for i in range(44100)))
    original = source.read_bytes()
    task_id, workspace = new_task(tmp_path, "AUDIO", source=str(source), source_type="LOCAL_FILE",
                                  options={"audio_format": extension})
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        assert task.status == "COMPLETED", task.error_message
        assert Path(task.output_path).suffix == "." + extension
        assert Path(task.export_path).parent == tmp_path / "finished" / "音频"
        assert Path(task.output_path).stat().st_size > 1000
        probe = read_json(workspace / "00_source/metadata/download_audio_probe.json")
        audio = next(item for item in probe["streams"] if item["codec_type"] == "audio")
        assert audio["channels"] == 2 and audio["sample_rate"] == "44100"
        assert source.read_bytes() == original
        clear_workspace_cache(workspace)
        assert Path(task.output_path).is_file() and Path(task.export_path).is_file()


@pytest.mark.asyncio
async def test_export_conflicts_and_cancel_do_not_destroy_files(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"new content")
    target = tmp_path / "output.bin"
    target.write_bytes(b"existing content")
    result = await _copy_unique(source, target, lambda: False)
    assert result.name == "output (2).bin"
    assert target.read_bytes() == b"existing content"
    with pytest.raises(PipelineCancelled):
        await _copy_unique(source, target, lambda: True)
    assert not (tmp_path / "output (3).bin").exists()
    assert result.read_bytes() == source.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("duration,expected", [(180.17, "FAILED"), (745.0, "COMPLETED")])
async def test_bangumi_preview_is_not_exported_or_reused_after_login(tmp_path, monkeypatch, duration, expected):
    async def acquire(self, source, paths, **kwargs):
        path = paths.media / "source.mp4"
        path.write_bytes(b"download")
        meta = paths.metadata / "ytdlp.json"
        write_json(meta, {"extractor_key": "BiliBiliBangumi", "duration": 745.216})
        return MediaAcquisitionResult("URL", source, str(path), "节目", 745.216, "mp4",
                                      True, True, str(meta), "yt-dlp")

    async def probe(self, media_path, paths, **kwargs):
        stream = MediaStream(0, "video", "h264", duration, width=852, height=480)
        return MediaInfo("mp4", duration, True, True, 1, (), (stream,), "")

    monkeypatch.setattr(YtDlpSource, "acquire", acquire)
    monkeypatch.setattr(FfprobeProvider, "probe", probe)
    task_id, workspace = new_task(tmp_path, "VIDEO", options={"video_quality": 480})
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        assert task.status == expected
        if expected == "FAILED":
            assert task.error_code == "MEDIA_LOGIN_REQUIRED" and "试看" in task.error_message
            assert not (workspace / "00_source/media/source.mp4").exists()
            assert not task.export_path and not (tmp_path / "finished").exists()
        else:
            assert Path(task.export_path).is_file()


@pytest.mark.asyncio
async def test_video_export_preserves_downloaded_video_and_audio(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg/ffprobe required for video export")
    fixture = tmp_path / "fixture.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=size=32x32",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "0.25", "-c:v", "mpeg4",
                    "-c:a", "aac", str(fixture)], check=True, timeout=15)

    async def download_fixture(self, source, paths, **kwargs):
        assert not self.audio_only
        destination = paths.media / "clip.mp4"
        shutil.copyfile(fixture, destination)
        meta = paths.metadata / "ytdlp.json"
        write_json(meta, {"title": "示例课"})
        return MediaAcquisitionResult("URL", source, str(destination), "示例课", 0.25, "mp4",
                                      True, True, str(meta), "fixture")

    monkeypatch.setattr(YtDlpSource, "acquire", download_fixture)
    task_id, workspace = new_task(tmp_path, "VIDEO")
    await run_real_pipeline(task_id)
    with SessionLocal() as session:
        task = TaskService(session).get(task_id)
        assert task.status == "COMPLETED", task.error_message
        assert Path(task.export_path).parent == tmp_path / "finished" / "视频"
        assert Path(task.snapshot.snapshot_json["paths"]["inbox"]) == tmp_path / "finished"
        assert task.media_info["has_video"] and task.media_info["has_audio"]
        clear_workspace_cache(workspace)
        assert Path(task.export_path).read_bytes() == Path(task.output_path).read_bytes() == fixture.read_bytes()


@pytest.mark.parametrize("language,policy,expected", [
    ("ja", "prefer_manual", [("ja", "manual"), ("ja", "automatic")]),
    ("en", "manual_only", [("en", "manual")]),
    ("zh", "automatic_only", [("zh-Hans", "automatic")]),
])
def test_subtitle_preferences_are_strict(language, policy, expected):
    metadata = {"subtitles": {"zh-CN": [1], "en": [1], "ja": [1]},
                "automatic_captions": {"zh-Hans": [1], "ja": [1]}}
    assert _subtitle_tracks(metadata, (language,), policy) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("video_id", ["BV1xx411c7mD", "av12345"])
async def test_bilibili_uses_selected_cid_and_language_without_leaking_cookies(tmp_path, monkeypatch, video_id):
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    seen = []
    cookies = httpx.Cookies()
    cookies.set("SESSDATA", "test-only", domain=".bilibili.com")
    monkeypatch.setattr("app.providers.subtitles.website_login_manager.request_cookies", lambda *a: cookies)

    async def handler(request):
        seen.append(request)
        if request.url.path == "/x/web-interface/view":
            assert "test-only" in request.headers.get("cookie", "")
            expected_id = {"aid": "12345"} if video_id.startswith("av") else {"bvid": video_id}
            assert dict(request.url.params) == expected_id
            return httpx.Response(200, json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "title": "课程", "pages": [
                {"page": 2, "cid": 22, "part": "二"}, {"page": 1, "cid": 11, "part": "一"},
            ]}})
        if request.url.path == "/x/player/wbi/v2":
            assert dict(request.url.params) == {"bvid": "BV1xx411c7mD", "cid": "22"}
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": [
                {"lan": "zh-CN", "subtitle_url": "https://aisubtitle.hdslb.com/zh"},
                {"lan": "jp", "subtitle_url": "//aisubtitle.hdslb.com/ja"},
            ]}}})
        assert request.url.path == "/ja" and "cookie" not in request.headers
        return httpx.Response(200, json={"body": [{"from": 1, "to": 2, "content": "日本語"}]})

    result = await BilibiliSubtitleSource(languages=("ja",), transport=httpx.MockTransport(handler)).acquire_if_available(
        f"https://www.bilibili.com/video/{video_id}?p=2", paths,
        cancel_check=lambda: False, progress=lambda *a: None,
    )
    assert result is not None and result.language == "jp"
    assert len(seen) == 3
    assert read_json(Path(result.manifest_path))["cid"] == 22


@pytest.mark.asyncio
async def test_missing_page_metadata_does_not_substitute_the_first_page(tmp_path):
    def handler(request):
        assert request.url.path == "/x/web-interface/view"
        return httpx.Response(200, json={"code": 0, "data": {"cid": 11, "title": "P1"}})

    result = await BilibiliSubtitleSource(transport=httpx.MockTransport(handler)).acquire_if_available(
        "https://www.bilibili.com/video/BV1xx411c7mD?p=2", WorkspacePaths.from_root(tmp_path),
        cancel_check=lambda: False, progress=lambda *a: None,
    )
    assert result is None


@pytest.mark.asyncio
async def test_bilibili_player_is_used_before_ytdlp(tmp_path, monkeypatch):
    sentinel = object()
    async def direct(*args, **kwargs):
        return sentinel
    monkeypatch.setattr(BilibiliSubtitleSource, "acquire_if_available", direct)
    result = await YtDlpSubtitleSource("must-not-execute").acquire(
        "https://www.bilibili.com/video/BV1xx411c7mD", WorkspacePaths.from_root(tmp_path),
        cancel_check=lambda: False, progress=lambda *a: None,
    )
    assert result is sentinel
