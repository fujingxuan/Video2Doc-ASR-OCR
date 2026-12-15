from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx

from app.core.errors import PipelineError
from app.providers.ocr import OcrBlock, OcrResult
from app.providers.subtitles import (
    BilibiliSubtitleSource,
    YtDlpSubtitleSource,
    _caption_cues,
    import_subtitle,
    _subtitle_get,
)
from app.storage.workspace import WorkspacePaths, write_json


class SubtitleRunner:
    def __init__(self, *, create_subtitle: bool = True) -> None:
        self.create_subtitle = create_subtitle
        self.calls: list[tuple[str, ...]] = []

    async def run(self, args, **kwargs):
        normalized = tuple(str(item) for item in args)
        self.calls.append(normalized)
        if "--dump-single-json" in normalized:
            return SimpleNamespace(stdout_lines=('{"subtitles":{},"automatic_captions":{}}',))
        if self.create_subtitle:
            output = Path(normalized[normalized.index("--output") + 1])
            subtitle = Path(str(output).replace("%(ext)s", "zh-CN.vtt"))
            subtitle.parent.mkdir(parents=True, exist_ok=True)
            subtitle.write_text(
                "WEBVTT\n\n00:00:00.500 --> 00:00:01.800\n从链接抓取的中文字幕。\n",
                encoding="utf-8",
            )
        callback = kwargs.get("stdout_callback")
        if callback:
            callback("[download] Writing video subtitles")
        return SimpleNamespace(stderr_log=kwargs["log_dir"] / "ytdlp_subtitles.stderr.log")


@pytest.mark.asyncio
async def test_ytdlp_subtitle_source_fetches_chinese_caption_and_reuses_it(
    tmp_path: Path,
) -> None:
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    write_json(
        paths.metadata / "ytdlp.json",
        {
            "subtitles": {"zh-CN": [{"ext": "vtt"}]},
            "automatic_captions": {"en": [{"ext": "vtt"}]},
        },
    )
    runner = SubtitleRunner()
    progress: list[tuple[float | None, str]] = []
    provider = YtDlpSubtitleSource("yt-dlp", runner)

    acquired = await provider.acquire(
        "https://example.com/watch?v=123",
        paths,
        cancel_check=lambda: False,
        progress=lambda value, message: progress.append((value, message)),
    )
    reused = await provider.acquire(
        "https://example.com/watch?v=123",
        paths,
        cancel_check=lambda: False,
        progress=lambda value, message: progress.append((value, message)),
    )

    assert len(runner.calls) == 1
    command = runner.calls[0]
    assert "--skip-download" in command
    assert "--write-subs" in command
    assert "--no-write-auto-subs" in command
    assert command[command.index("--sub-langs") + 1] == "zh-CN"
    assert acquired.path == reused.path
    assert acquired.language == "zh-CN"
    assert acquired.source_kind == "manual"
    assert acquired.sha256
    imported = import_subtitle(
        Path(acquired.path),
        language=acquired.language,
        provider=acquired.provider,
    )
    assert imported.segments[0].text == "从链接抓取的中文字幕。"
    assert imported.segments[0].language == "zh-CN"
    assert imported.segments[0].provider == "yt-dlp-subtitle"

    Path(acquired.path).write_text("damaged", encoding="utf-8")
    repaired = await provider.acquire(
        "https://example.com/watch?v=123",
        paths,
        cancel_check=lambda: False,
        progress=lambda value, message: progress.append((value, message)),
    )
    assert len(runner.calls) == 2
    assert repaired.sha256 == acquired.sha256


@pytest.mark.asyncio
async def test_ytdlp_subtitle_source_reports_missing_captions(tmp_path: Path) -> None:
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    write_json(paths.metadata / "ytdlp.json", {"subtitles": {}, "automatic_captions": {}})
    runner = SubtitleRunner(create_subtitle=False)

    with pytest.raises(PipelineError) as captured:
        await YtDlpSubtitleSource("yt-dlp", runner).acquire(
            "https://example.com/watch?v=missing",
            paths,
            cancel_check=lambda: False,
            progress=lambda _value, _message: None,
        )

    assert captured.value.code == "SUBTITLE_NOT_FOUND"
    assert "所选语言" in captured.value.user_message
    probe, = runner.calls
    assert {"--simulate", "--write-subs", "--write-auto-subs"} <= set(probe)


@pytest.mark.asyncio
@pytest.mark.parametrize(("mid", "requires_login", "expected"), [
    (0, True, "MEDIA_LOGIN_REQUIRED"),
    (0, False, "SUBTITLE_NOT_FOUND"),
    (123, True, "SUBTITLE_NOT_FOUND"),
])
async def test_bilibili_empty_tracks_respect_player_login_state(tmp_path, monkeypatch, mid, requires_login, expected):
    from functools import partial
    from app.providers import subtitles

    def respond(request):
        if request.url.path == "/x/web-interface/view":
            data = {"pages": [{"page": 1, "cid": 43670897745}]}
        else:
            data = {"login_mid": mid, "need_login_subtitle": requires_login,
                    "subtitle": {"subtitles": []}}
        return httpx.Response(200, json={"code": 0, "data": data})

    monkeypatch.setattr(subtitles, "BilibiliSubtitleSource",
                        partial(BilibiliSubtitleSource, transport=httpx.MockTransport(respond)))
    paths = WorkspacePaths.from_root(tmp_path)
    paths.create()
    runner = SubtitleRunner(create_subtitle=False)
    with pytest.raises(PipelineError) as caught:
        await YtDlpSubtitleSource("yt-dlp", runner).acquire(
            "https://www.bilibili.com/video/BV1CKs36NE24?t=686.0", paths,
            cancel_check=lambda: False, progress=lambda *_: None,
        )
    assert caught.value.code == expected
    if expected == "MEDIA_LOGIN_REQUIRED":
        assert caught.value.retryable and not runner.calls


@pytest.mark.asyncio
async def test_bilibili_subtitle_download_resumes_original_page_after_login(tmp_path, monkeypatch):
    from functools import partial
    from app.pipeline.downloads import run_download
    from app.providers import subtitles, website_auth

    source = "https://www.bilibili.com/video/BV1CKs36NE24?t=686.0"
    manager = website_auth.WebsiteLoginManager(tmp_path / "sessions")
    monkeypatch.setattr(subtitles, "website_login_manager", manager)
    monkeypatch.setattr(website_auth, "website_login_manager", manager)
    opened = []
    player_requests = []
    async def open_login(url):
        opened.append(url)
        return website_auth.LoginBrowser(url, "")
    async def capture(url):
        return website_auth.CookieBundle(({"name": "SESSDATA", "value": "fixture",
            "domain": ".bilibili.com", "path": "/", "secure": True},))
    monkeypatch.setattr(manager, "open", open_login)
    monkeypatch.setattr(manager, "capture", capture)

    def respond(request):
        if request.url.path == "/x/web-interface/view":
            data = {"bvid": "BV1CKs36NE24", "title": "字幕验证",
                    "pages": [{"page": 1, "cid": 43670897745, "duration": 747}]}
        elif request.url.host == "api.bilibili.com":
            logged_in = "SESSDATA=fixture" in request.headers.get("cookie", "")
            player_requests.append((request.url.params["cid"], logged_in))
            tracks = [{"lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/zh"}] if logged_in else []
            data = {"login_mid": 123 if logged_in else 0, "need_login_subtitle": True,
                    "subtitle": {"subtitles": tracks}}
        else:
            assert request.url.host == "aisubtitle.hdslb.com" and "cookie" not in request.headers
            return httpx.Response(200, json={"body": [
                {"from": 0.0, "to": 1.5, "content": "第一句"},
                {"from": 685.95, "to": 687.0, "content": "时间戳处的字幕"}]})
        return httpx.Response(200, json={"code": 0, "data": data})

    monkeypatch.setattr(subtitles, "BilibiliSubtitleSource",
                        partial(BilibiliSubtitleSource, transport=httpx.MockTransport(respond)))
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    # Older failed tasks already have anonymous video metadata in their workspace.
    write_json(paths.metadata / "ytdlp.json", {"subtitles": {}, "automatic_captions": {}})
    tracker = SimpleNamespace(start=lambda *a, **kw: None, complete=lambda **kw: None, progress=lambda *_: None)
    result = await run_download(task_id=13, source=source, source_type="URL", paths=paths,
        snapshot={"output_mode": "SUBTITLE", "tools": {"ytdlp": "missing-test-executable"},
                  "paths": {"inbox": str(paths.output)}}, tracker=tracker,
        cancelled=lambda: False, auto_login=True, cookies_file=None)
    assert player_requests == [("43670897745", False), ("43670897745", True)]
    assert len(opened) == 1 and manager.cached(source)
    assert (result["provider"], result["source_kind"], result["cue_count"]) == ("bilibili-player-api", "automatic", 2)
    assert [s.start_time for s in import_subtitle(Path(result["export_path"])).segments] == [0.0, 685.95]


@pytest.mark.asyncio
async def test_bilibili_player_api_fallback_downloads_public_caption(tmp_path: Path) -> None:
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"pages": [{"cid": 12345}]}},
            )
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "zh-CN",
                                    "subtitle_url": "//aisubtitle.hdslb.com/subtitle.json",
                                    "ai_type": 1,
                                }
                            ]
                        }
                    },
                },
            )
        if request.url.host == "aisubtitle.hdslb.com":
            return httpx.Response(
                200,
                json={
                    "body": [
                        {"from": 0.5, "to": 1.8, "content": "播放器字幕"},
                        {"from": 2.0, "to": 3.0, "content": "第二句"},
                    ]
                },
            )
        raise AssertionError(str(request.url))

    acquired = await BilibiliSubtitleSource(
        transport=httpx.MockTransport(handler)
    ).acquire_if_available(
        "https://www.bilibili.com/video/BV1bsgx6EEUf?p=1",
        paths,
        cancel_check=lambda: False,
        progress=lambda _value, _message: None,
    )

    assert acquired is not None
    assert acquired.provider == "bilibili-player-api"
    assert acquired.source_kind == "automatic"
    imported = import_subtitle(Path(acquired.path), provider=acquired.provider)
    assert [item.text for item in imported.segments] == ["播放器字幕", "第二句"]


def test_embedded_caption_observations_merge_stable_ocr_text() -> None:
    def result(timestamp: float, text: str) -> OcrResult:
        return OcrResult(
            provider="mock-ocr",
            model="ocr",
            text=text,
            blocks=(),
            raw_response_reference="mock.json",
            frame_id=f"frame-{timestamp}",
            media_timestamp=timestamp,
        )

    cues = _caption_cues(
        (
            result(0.0, "第一句字幕"),
            result(1.0, "第一句字幕。"),
            result(2.0, "第二句字幕"),
            result(3.0, ""),
        ),
        duration=4.0,
        interval_seconds=1.0,
    )

    assert [item[2] for item in cues] == ["第一句字幕。", "第二句字幕"]
    assert cues[0][:2] == (0.0, 1.5)
    assert cues[1][:2] == (1.5, 2.5)


def test_embedded_caption_prefers_large_lower_text_over_page_noise() -> None:
    blocks = (
        OcrBlock("Chinese", (469, 0, 1370, 238), 0.99),
        OcrBlock("71", (267, 40, 309, 69), 0.99),
        OcrBlock("把付费用户的单条字数上限", (328, 213, 1156, 288), 0.999),
        OcrBlock("54", (279, 270, 318, 299), 0.99),
    )
    result = OcrResult(
        provider="mock-ocr",
        model="ocr",
        text="\n".join(block.text for block in blocks),
        blocks=blocks,
        raw_response_reference="mock.json",
        media_timestamp=5.0,
    )

    cues = _caption_cues((result,), duration=6.0, interval_seconds=1.0)

    assert cues == [(4.5, 5.5, "把付费用户的单条字数上限")]


@pytest.mark.asyncio
async def test_subtitle_tries_next_track_and_ignores_stale_or_partial_files(tmp_path):
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    write_json(paths.metadata / "ytdlp.json", {
        "subtitles": {"zh-CN": [{"ext": "vtt"}]},
        "automatic_captions": {"zh-CN": [{"ext": "json3"}]},
    })
    stale = paths.source / "subtitles" / "source.zh-CN.vtt"
    stale.parent.mkdir(parents=True)
    stale.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n错误的旧字幕\n", encoding="utf-8")

    class Runner:
        calls = []
        async def run(self, args, **kwargs):
            self.calls.append(args)
            output = Path(args[args.index("--output") + 1])
            if "--write-subs" in args:
                output.with_name("source.zh-CN.vtt.part").write_text("unfinished", encoding="utf-8")
                raise PipelineError("PROCESS_FAILED", "manual track unavailable")
            write_json(output.with_name("source.zh-CN.json3"), {"events": [
                {"tStartMs": 500, "dDurationMs": 1200, "segs": [{"utf8": "有效字幕"}]},
            ]})
    runner = Runner()
    acquired = await YtDlpSubtitleSource("yt-dlp", runner).acquire(
        "https://example.com/video", paths, cancel_check=lambda: False, progress=lambda *args: None)
    assert len(runner.calls) == 2
    assert acquired.source_kind == "automatic" and acquired.subtitle_format == "json3"
    assert import_subtitle(Path(acquired.path)).segments[0].text == "有效字幕"
    assert stale.read_text(encoding="utf-8").endswith("错误的旧字幕\n")


@pytest.mark.asyncio
async def test_bilibili_continues_after_endpoint_and_track_failure(tmp_path):
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    seen = []
    async def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(200, json={"code": 0, "data": {
                "title": "测试视频", "pages": [{"cid": 7, "duration": 2}],
            }})
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(503)
        if request.url.path == "/x/player/v2":
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": [
                {"lan": "zh-CN", "subtitle_url": "https://aisubtitle.hdslb.com/missing"},
                {"lan": "ai-zh", "ai_type": 1, "subtitle_url": "https://aisubtitle.hdslb.com/automatic"},
            ]}}})
        if request.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, json={"body": [{"from": 0.0, "to": 1.5, "content": "自动字幕"}]})
    acquired = await BilibiliSubtitleSource(transport=httpx.MockTransport(handler)).acquire_if_available(
        "https://www.bilibili.com/video/BV1xx411c7mD", paths,
        cancel_check=lambda: False, progress=lambda *args: None)
    assert acquired is not None and acquired.source_kind == "automatic"
    assert seen.count("/x/player/wbi/v2") == 2
    assert "/x/player/v2" in seen and "/missing" in seen
    assert (paths.metadata / "ytdlp.json").is_file()


@pytest.mark.asyncio
async def test_bilibili_invalid_page_does_not_silently_select_another_page(tmp_path):
    paths = WorkspacePaths.from_root(tmp_path / "task")
    paths.create()
    async def handler(request):
        assert request.url.path == "/x/web-interface/view"
        return httpx.Response(200, json={"code": 0, "data": {"pages": [{"cid": 7}]}})
    acquired = await BilibiliSubtitleSource(transport=httpx.MockTransport(handler)).acquire_if_available(
        "https://www.bilibili.com/video/BV1xx411c7mD?p=9", paths,
        cancel_check=lambda: False, progress=lambda *args: None)
    assert acquired is None


@pytest.mark.asyncio
async def test_subtitle_http_cancellation_stops_inflight_request():
    import asyncio
    cancelled = False
    finished = asyncio.Event()
    async def handler(request):
        nonlocal cancelled
        cancelled = True
        try:
            await asyncio.sleep(10)
        finally:
            finished.set()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PipelineError) as error:
            await _subtitle_get(client, "https://example.com/subtitle", lambda: cancelled)
    assert error.value.code == "PROCESS_CANCELLED"
    assert finished.is_set()


@pytest.mark.parametrize("text", ["00:00:01.000 -->", "00:00:00.000 --> 00:00:nan\nbody"])
def test_invalid_vtt_timing_does_not_crash_parser(tmp_path, text):
    path = tmp_path / "bad.vtt"
    path.write_text(text, encoding="utf-8")
    try:
        imported = import_subtitle(path)
        assert all(segment.end_time is None for segment in imported.segments)
    except PipelineError as error:
        assert error.code == "SUBTITLE_EMPTY"
