import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import PipelineCancelled, PipelineError
from app.db.base import Base
from app.models import Task
from app.pipeline.downloads import run_download
from app.pipeline.real import run_real_pipeline
from app.providers.download_extras import read_danmaku
from app.providers.media import YtDlpSource
from app.providers.process import ExternalProcessRunner, ProcessResult
from app.providers.video_formats import select_video_format, video_tracks
from app.providers.web_preview import describe_page
from app.providers.website_auth import _replace_auth
from app.providers.ytdlp_options import default_ytdlp_executable
from app.schemas.api import TaskBatchCreate, TaskInput
from app.services.tasks import TaskService
from app.storage.workspace import WorkspacePaths
from app.workers.queue import SerialQueueWorker


def fmt(key, w, h, audio="none", **extra):
    return dict(format_id=key, width=w, height=h, vcodec="h264", acodec=audio,
                url=f"https://example.org/{key}.mp4", ext="mp4", **extra)


@pytest.mark.parametrize("url", ["https://youtu.be/abc?t=2", "https://vimeo.com/1234",
                                "https://v.douyin.com/abc/", "https://xhslink.com/a/abc",
                                "https://www.tiktok.com/@creator/video/123", "https://cdn.example.org/clip.mp4?x=1&sig=a%2Fb"])
def test_share_text_preserves_other_platform_and_query(url):
    assert TaskInput(source=f"复制播放 {url}，分享", source_type="URL").source == url


def test_track_selection_filters_drm_caps_portrait_and_keeps_high_fps():
    metadata = {"formats": [fmt("360", 360, 640, "aac"), fmt("portrait", 720, 1280, fps=30),
                            fmt("highfps", 720, 1280, fps=60), fmt("full", 1080, 1920),
                            fmt("locked", 720, 1280, has_drm=True)]}
    assert [t["id"] for t in video_tracks(metadata)] == ["360", "portrait", "highfps", "full"]
    assert select_video_format(metadata, {"video_quality": 720}) == 'bv*[format_id="highfps"]+ba/bv*[format_id="highfps"]'
    assert select_video_format(metadata, {"video_format_id": "360"}) == 'bv*[format_id="360"]'
    with pytest.raises(PipelineError, match="画质"):
        select_video_format(metadata, {"video_quality": 144})
    with pytest.raises(PipelineError, match="画质"):
        select_video_format(metadata, {"video_format_id": "locked"})


def test_height_only_mp4_counts_as_video_without_exceeding_cap():
    # Signed-out BiliBiliBangumi can return just one muxed stream, without
    # any codec or width fields. It still has an explicit video extension.
    metadata = {"formats": [
        {"format_id": "32", "height": 480, "video_ext": "mp4", "ext": "mp4"},
        {"format_id": "audio", "vcodec": "none", "height": 360, "acodec": "aac"},
        {"format_id": "unidentified", "height": 360},
        {"format_id": "drm", "height": 360, "video_ext": "mp4", "has_drm": True},
    ]}
    assert [t["id"] for t in video_tracks(metadata)] == ["32"]
    assert select_video_format(metadata, {"video_quality": 480}) == 'bv*[format_id="32"]+ba/bv*[format_id="32"]'
    with pytest.raises(PipelineError, match="480p"):
        select_video_format(metadata, {"video_quality": 360})


@pytest.mark.parametrize(("options", "expected"), [
    ({"video_quality": 720}, b"hd+audio"),
    ({"video_quality": 360}, b"30016+audio"),
    ({"video_quality": 1080}, b"100027+audio"),
    ({"video_quality": 1440}, b"100027+audio"),
    ({"video_format_id": "18"}, b"18"),
])
def test_selector_matches_installed_downloader(tmp_path, options, expected):
    exe = shutil.which(default_ytdlp_executable())
    if not exe:
        pytest.skip("yt-dlp is not installed")
    formats = [fmt("18", 426, 240, "aac"), fmt("30016", 640, 360), fmt("hd", 1280, 720),
               fmt("100027", 1920, 1080), fmt("large", 3840, 2160),
               {"format_id": "audio", "vcodec": "none", "acodec": "aac", "ext": "m4a",
                "url": "https://cdn.example.org/audio.m4a"}]
    info = {"id": "sample", "title": "sample", "extractor": "generic", "extractor_key": "Generic",
            "webpage_url": "https://example.org/sample", "formats": formats}
    file = tmp_path / "sample.info.json"
    file.write_text(json.dumps(info), encoding="utf-8")
    selector = select_video_format(info, options)
    p = subprocess.run([exe, "--ignore-config", "--load-info-json", str(file), "--simulate", "--no-warnings",
                        "--format", selector, "--print", "%(format_id)s"], capture_output=True, timeout=45)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == expected


def test_session_options_precede_end_of_options_marker():
    command = _replace_auth(["yt-dlp", "--cookies", "old", "--", "https://example.org"],
                            ["--cookies", "new"])
    assert command == ["yt-dlp", "--cookies", "new", "--", "https://example.org"]


def test_playlist_choices_public_fields_pagination_and_format_scope():
    url = "https://vimeo.com/123"
    entries = [{"url": url, "title": "lecture"}, {"url": "file:///private"}, {"url": url}] + [None] * 98
    result = describe_page("https://example.com/album", {"_type": "playlist", "entries": entries,
                           "http_headers": {"Cookie": "secret"}}, 101)
    assert result["entries"] == [{"source": url, "title": "lecture", "index": 101}]
    assert result["next_start"] == 201 and "secret" not in str(result)
    with pytest.raises(ValidationError):
        TaskBatchCreate(output_mode="VIDEO", inputs=[TaskInput(source=url, source_type="URL")],
                        download_options={"video_format_id": "137", "video_format_source": url + "4"})


def test_danmaku_xml_and_ass(tmp_path):
    data = '<i><d p="1.25,1,25,16711680,0">你好{test}</d><d p="2,5,24,255,0">顶部</d></i>'.encode()
    src = tmp_path / "input.xml"
    src.write_bytes(data)
    copy = tmp_path / "output.xml"
    read_danmaku(src, copy, "xml")
    assert copy.read_bytes() == data
    dest = tmp_path / "comments.ass"
    read_danmaku(src, dest, "ass")
    script = dest.read_text(encoding="utf-8-sig")
    assert "0:00:01.25" in script and "你好｛test｝" in script and script.count("Dialogue:") == 2
    src.write_text("<html>unavailable</html>")
    with pytest.raises(ValueError):
        read_danmaku(src, dest, "ass")


@pytest.mark.asyncio
async def test_pause_and_resume_preserves_partial_and_quality(tmp_path):
    source = "https://vimeo.com/123"
    paths = WorkspacePaths.from_root(tmp_path)
    paths.create()
    commands = []
    class Runner:
        async def run(self, args, **kwargs):
            if "--dump-single-json" in args:
                metadata = {"formats": [fmt("720", 1280, 720, "aac")]}
                return ProcessResult(tuple(args), 0, (json.dumps(metadata),), (), 0, tmp_path, tmp_path)
            commands.append(args)
            destination = Path(args[args.index("--output") + 1].replace("%(ext)s", "mp4"))
            partial = destination.with_suffix(".mp4.part")
            if len(commands) == 1:
                partial.write_bytes(b"half")
                raise PipelineCancelled()
            assert partial.read_bytes() == b"half"
            destination.write_bytes(b"complete")
            kwargs["stdout_callback"]("VIDEO2DOC_FILE:" + str(destination))
    provider = YtDlpSource("downloader", Runner(), download_options={"video_quality": 720, "rate_limit_kib": 128})
    with pytest.raises(PipelineError, match="取消"):
        await provider.acquire(source, paths, cancel_check=lambda: False, progress=lambda *_: None)
    result = await provider.acquire(source, paths, cancel_check=lambda: False, progress=lambda *_: None)
    assert Path(result.local_media_path).read_bytes() == b"complete"
    assert all(c[c.index("--format")+1] == 'bv*[format_id="720"]' and c[c.index("--limit-rate")+1] == "128K" for c in commands)


@pytest.mark.asyncio
async def test_pause_running_task_and_requeue(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + (tmp_path / "pause.db").as_posix())
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.pipeline.real.SessionLocal", sessions)
    source = "https://vimeo.com/456"
    with sessions() as session:
        service = TaskService(session)
        task = service.create_batch(TaskBatchCreate(output_mode="VIDEO", inputs=[TaskInput(source=source, source_type="URL")]))[0]
        assert service.pause_download(task.id).status == "PAUSED"
        assert service.retry(task.id).status == "QUEUED"
        running = session.get(Task, task.id)
        running.status = "PROCESSING"
        running.processing_lane = "audio"
        session.commit()
    async def pause(*args, **kwargs):
        with sessions() as session:
            assert TaskService(session).pause_download(task.id).cancel_requested
        raise PipelineCancelled()
    monkeypatch.setattr(YtDlpSource, "acquire", pause)
    await run_real_pipeline(task.id)
    with sessions() as session:
        service = TaskService(session)
        assert service.get(task.id).status == "PAUSED"
        assert service.retry(task.id).status == "QUEUED"

@pytest.mark.asyncio
async def test_real_tools_export_capped_video_audio_and_companions(tmp_path, monkeypatch):
    exe = shutil.which(default_ytdlp_executable())
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not all([exe, ffmpeg, ffprobe]):
        pytest.skip("media tools are not installed")
    formats = []
    for ident, width, height in (("30016", 640, 360), ("hd", 1280, 720)):
        file = tmp_path / f"{ident}.mp4"
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"color=size={width}x{height}",
                        "-t", "0.24", "-c:v", "mpeg4", str(file)], check=True, timeout=15)
        formats.append({**fmt(ident, width, height), "url": file.as_uri()})
    audio = tmp_path / "audio.m4a"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440",
                    "-t", "0.24", "-c:a", "aac", str(audio)], check=True, timeout=15)
    formats.append({"format_id": "audio", "url": audio.as_uri(), "ext": "m4a", "acodec": "aac", "vcodec": "none"})
    cover = tmp_path / "poster.jpg"
    Image.new("RGB", (32, 32)).save(cover)
    comments = tmp_path / "comments.xml"
    comments.write_text('<i><d p="0.1,1,25,255">Hi</d></i>', encoding="utf-8")
    caption = tmp_path / "en.srt"
    caption.write_text("1\n00:00:00,010 --> 00:00:00,200\nHello\n", encoding="utf-8")
    chinese = tmp_path / "zh.srt"
    chinese.write_text("1\n00:00:00,010 --> 00:00:00,200\n你好\n", encoding="utf-8")
    url = "https://vimeo.com/123456"
    info = {"id": "example", "title": "Offline sample", "extractor": "generic", "extractor_key": "Generic",
            "webpage_url": url, "formats": formats, "thumbnail": cover.as_uri(),
            "subtitles": {"danmaku": [{"ext": "xml", "url": comments.as_uri()}],
                          "zh": [{"ext": "srt", "url": chinese.as_uri()}],
                          "en": [{"ext": "srt", "url": caption.as_uri()}]}}
    metadata = tmp_path / "fixture.info.json"
    metadata.write_text(json.dumps(info), encoding="utf-8")
    original_run = ExternalProcessRunner.run

    async def local_fixture(self, args, **kwargs):
        if str(args[0]) == exe:
            assert args[-1] == url
            trimmed = args[:-2] if args[-2] == "--" else args[:-1]
            args = [*trimmed, "--ignore-config", "--no-update", "--enable-file-urls", "--load-info-json", str(metadata)]
        return await original_run(self, args, **kwargs)

    monkeypatch.setattr(ExternalProcessRunner, "run", local_fixture)
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    tracker = SimpleNamespace(**{name: lambda *a, **kw: None for name in ["start", "complete", "progress"]})
    result = await run_download(task_id=7, source=url, source_type="URL", paths=paths, tracker=tracker,
                                cancelled=lambda: False, cookies_file=None, auto_login=False, snapshot={
                                    "output_mode": "VIDEO", "tools": {"ytdlp": exe, "ffmpeg": ffmpeg, "ffprobe": ffprobe},
                                    "download_options": {"video_quality": 360, "include_cover": True, "include_danmaku": True,
                                                         "danmaku_format": "ass", "subtitle_languages": ["zh", "en"],
                                                         "clean_subtitles": True},
                                    "paths": {"inbox": str(tmp_path / "export")}})
    assert result["warnings"] == []
    assert (result["width"], result["height"]) == (640, 360)
    root = tmp_path / "export"
    assert Path(result["export_path"]).parent == root / "视频"
    assert {Path(a["export_path"]).suffix: Path(a["export_path"]).parent for a in result["attachments"]} == {
        ".jpg": root / "封面", ".ass": root / "弹幕", ".srt": root / "字幕", ".txt": root / "字幕",
    }
    assert (root / "字幕" / "Offline sample-7.en.清洗.txt").read_text(encoding="utf-8").strip() == "Hello"
    assert (root / "字幕" / "Offline sample-7.zh.清洗.txt").read_text(encoding="utf-8").strip() == "你好"
    assert len(result["attachments"]) == 6
    for file in [result, *result["attachments"]]:
        assert (paths.root / file["artifact_path"]).read_bytes() == Path(file["export_path"]).read_bytes()
    streams = subprocess.check_output([ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
                                       result["export_path"]])
    assert {s["codec_type"] for s in json.loads(streams)["streams"]} == {"video", "audio"}

def test_two_downloads_use_distinct_slots_and_respect_worker_limit(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + (tmp_path / "slots.db").as_posix())
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.workers.queue.SessionLocal", sessions)
    with sessions() as session:
        tasks = TaskService(session).create_batch(TaskBatchCreate(output_mode="VIDEO", inputs=[
            TaskInput(source=f"https://vimeo.com/{i}", source_type="URL") for i in (21, 22, 23)
        ]))
        worker = SerialQueueWorker()
        assert [worker._claim_next_task(), worker._claim_next_task()] == [tasks[0].id, tasks[1].id]
        assert worker._claim_next_task() is None
        session.expire_all()
        first, second = [session.get(Task, task.id) for task in tasks[:2]]
        assert {first.processing_lane, second.processing_lane} == {"download-1", "download-2"}
        first.status = "COMPLETED"
        session.commit()
        assert worker._claim_next_task() == tasks[2].id
    engine.dispose()
