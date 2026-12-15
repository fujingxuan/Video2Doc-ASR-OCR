from __future__ import annotations

import copy
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.db.session import SessionLocal
from app.models import Task
from app.providers.bilibili import BilibiliVideoSource
from app.providers.website_auth import website_login_manager
from app.schemas.api import TaskBatchCreate, TaskInput, TaskUpdate
from app.services.tasks import TaskService
from app.storage.workspace import read_json


BV = "BV1xx411c7mD"
URL = f"https://www.bilibili.com/video/{BV}"


@pytest.mark.parametrize(("source", "expected"), [
    (BV, URL),
    ("av170001", "https://www.bilibili.com/video/av170001"),
    (f"bv{BV[2:]}?p=2", URL + "?p=2"),
    (f"https://m.bilibili.com/video/{BV}/?p=3&spm_id_from=share#comment", URL + "?p=3"),
    (f"【第三讲】 {URL}?p=2&vd_source=share。", URL + "?p=2"),
    ("【分享视频】 https://b23.tv/AbC123，推荐观看", "https://b23.tv/AbC123"),
    ("https://www.youtube.com/watch?v=test&list=other", "https://www.youtube.com/watch?v=test&list=other"),
    ("分享 https://example.com/video/BV1xx411c7mD", "https://example.com/video/BV1xx411c7mD"),
    ("https://example.com/video/BV1xx411c7mD", "https://example.com/video/BV1xx411c7mD"),
])
def test_media_url_normalization(source, expected):
    item = TaskInput(source=source, source_type="URL")
    assert item.source == expected
    assert item.original_source == (source if source != expected else None)


@pytest.mark.parametrize("source", [
    "", "BVshort", "av0", "file:///D:/video.mp4", "https://", "javascript:alert(1)",
    URL + "?p=0", URL + "?p=-1", URL + "?p=1.5", URL + "?p=", URL + "?p=1&p=2",
    URL + "\n" + URL, "分享 https://user:password@example.com/video/test",
    "https://user:password@www.bilibili.com/video/" + BV,
    "https://www.bilibili.com:9999/video/" + BV,
    URL + " " + URL,
])
def test_invalid_or_ambiguous_input_is_rejected_before_queue_creation(source):
    with pytest.raises(ValidationError):
        TaskInput(source=source, source_type="URL")


def test_local_media_path_is_not_treated_as_bilibili_input():
    source = rf"D:\Media\{BV}.mp4"
    assert TaskInput(source=source, source_type="LOCAL_FILE").source == source


@pytest.fixture
def video_data(monkeypatch):
    monkeypatch.setattr(website_login_manager, "request_cookies", lambda *_: None)
    return {"code": 0, "data": {
        "bvid": BV, "title": "线性代数课程",
        "pages": [
            {"page": 1, "cid": 101, "part": "行列式", "duration": 600},
            {"page": 2, "cid": 102, "part": "矩阵", "duration": 720},
            {"page": 3, "cid": 103, "part": "线性方程组", "duration": 840},
        ],
    }}


@pytest.mark.asyncio
async def test_preview_selects_linked_part_and_reuses_only_configured_cookie_jar(video_data, monkeypatch):
    cookies = httpx.Cookies()
    cookies.set("session", "test-session", domain=".bilibili.com")
    monkeypatch.setattr(website_login_manager, "request_cookies", lambda source, file: (
        cookies if source == "https://www.bilibili.com/" and file == "configured.txt" else None
    ))

    def handler(request):
        assert request.url.host == "api.bilibili.com"
        assert request.url.params["bvid"] == BV
        assert request.headers["cookie"] == "session=test-session"
        return httpx.Response(200, json=video_data)

    result = await BilibiliVideoSource(
        cookies_file="configured.txt", transport=httpx.MockTransport(handler),
    ).preview(URL + "?p=2")
    assert result["selected_page"] == 2
    assert [item["page"] for item in result["parts"]] == [1, 2, 3]
    assert result["parts"][1]["source"] == URL + "?p=2"
    assert result["parts"][1]["duration"] == 720
    assert result["parts"][1]["task_title"] == "P2 矩阵 — 线性代数课程"
    assert "test-session" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(("suffix", "redirect", "expected"), [("", "?p=3", 3), ("?p=2", "", 2)])
async def test_short_link_resolves_without_losing_selected_part(video_data, suffix, redirect, expected):
    visited = []

    def handler(request):
        visited.append(request.url.host)
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"location": URL + redirect})
        assert request.url.host == "api.bilibili.com"
        return httpx.Response(200, json=video_data)

    result = await BilibiliVideoSource(transport=httpx.MockTransport(handler)).preview(
        "https://b23.tv/AbC123" + suffix,
    )
    assert result["selected_page"] == expected
    assert visited == ["b23.tv", "api.bilibili.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("location", [
    "http://127.0.0.1/private", "https://bilibili.com.evil.test/video/" + BV,
    "file:///D:/local", "https://user:secret@www.bilibili.com/video/" + BV,
])
async def test_short_link_never_follows_non_video_destinations(video_data, location):
    visited = []

    def handler(request):
        visited.append(str(request.url))
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(AppError):
        await BilibiliVideoSource(transport=httpx.MockTransport(handler)).preview("https://b23.tv/AbC123")
    assert len(visited) == 1


@pytest.mark.asyncio
async def test_redirect_loop_is_bounded(video_data):
    visited = []

    def handler(request):
        visited.append(request.url)
        return httpx.Response(302, headers={"location": "/loop"})

    with pytest.raises(AppError, match="跳转次数"):
        await BilibiliVideoSource(transport=httpx.MockTransport(handler)).preview("https://b23.tv/loop")
    assert len(visited) == 5


@pytest.mark.asyncio
async def test_out_of_range_part_does_not_fall_back_to_first(video_data):
    source = BilibiliVideoSource(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=video_data)))
    with pytest.raises(AppError, match="没有 P9"):
        await source.preview(URL + "?p=9")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [-101, -403, -404, -412])
async def test_unavailable_video_has_actionable_error(video_data, code):
    source = BilibiliVideoSource(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"code": code, "message": "upstream-internal-detail"}),
    ))
    with pytest.raises(AppError) as error:
        await source.preview(BV)
    assert error.value.code == "media_preview_unavailable"
    assert "upstream-internal-detail" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "duplicate", "invalid_page", "invalid_bvid"])
async def test_bad_upstream_metadata_is_not_offered_as_tasks(video_data, change):
    data = copy.deepcopy(video_data)
    if change == "missing":
        data["data"]["pages"] = []
    elif change == "duplicate":
        data["data"]["pages"].append(data["data"]["pages"][0])
    elif change == "invalid_page":
        data["data"]["pages"][0]["page"] = -1
    else:
        data["data"]["bvid"] = "unexpected"
    source = BilibiliVideoSource(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)))
    with pytest.raises(AppError) as error:
        await source.preview(BV)
    assert error.value.code == "media_preview_invalid"


def test_bilibili_task_sources_and_original_input_survive_creation_and_edit(clean_database):
    original = f"【课程分享】 {URL}?p=2&share_source=copy"
    payload = TaskBatchCreate(pipeline_mode="SIMULATED", inputs=[
        TaskInput(source=original, source_type="URL", text_source="SUBTITLE", title="矩阵"),
        TaskInput(source=URL + "?p=3", source_type="URL", original_source=original, title="方程组"),
    ])
    with SessionLocal() as session:
        tasks = TaskService(session).create_batch(payload)
        assert [task.source for task in tasks] == [URL + "?p=2", URL + "?p=3"]
        assert tasks[0].workspace_path != tasks[1].workspace_path
        for task in tasks:
            snapshot = session.get(Task, task.id).snapshot.snapshot_json
            assert snapshot["input"]["original_source"] == original
            assert read_json(Path(task.workspace_path) / "task_config.json")["input"] == snapshot["input"]
        assert session.get(Task, tasks[0].id).snapshot.snapshot_json["subtitle"]["source_url"] == URL + "?p=2"
        updated = TaskService(session).update(tasks[0].id, TaskUpdate(
            pipeline_mode="SIMULATED", input=TaskInput(source=BV, source_type="URL"),
        ))
        assert updated.source == URL
        assert session.get(Task, updated.id).snapshot.snapshot_json["input"]["original_source"] == BV
        TaskService(session).update(updated.id, TaskUpdate(
            pipeline_mode="SIMULATED", input=TaskInput(source=URL, source_type="URL", title="新标题"),
        ))
        snapshot = session.get(Task, updated.id).snapshot.snapshot_json
        assert snapshot["input"]["original_source"] == BV
        assert snapshot["input"]["title"] == "新标题"
        assert read_json(Path(updated.workspace_path) / "task_config.json")["input"] == snapshot["input"]


def test_preview_api_uses_settings_and_returns_part_schema(client, monkeypatch, video_data):
    async def preview(self, source):
        assert source == BV
        return {"source": URL, "bvid": BV, "title": "课程", "selected_page": 1, "parts": [
            {"page": 1, "cid": 101, "title": "行列式", "duration": 600, "source": URL + "?p=1", "task_title": "课程"},
        ]}

    monkeypatch.setattr(BilibiliVideoSource, "preview", preview)
    response = client.post("/api/v1/media/bilibili/preview", json={"source": BV})
    assert response.status_code == 200
    assert response.json()["parts"][0]["cid"] == 101
    assert client.post("/api/v1/media/bilibili/preview", json={"source": ""}).status_code == 422


def test_failed_batch_validation_does_not_create_partial_task_list(client):
    before = {item["id"] for item in client.get("/api/v1/tasks").json()}
    response = client.post("/api/v1/tasks", json={"pipeline_mode": "SIMULATED", "inputs": [
        {"source": BV, "source_type": "URL"},
        {"source": URL + "?p=0", "source_type": "URL"},
    ]})
    assert response.status_code == 422
    assert {item["id"] for item in client.get("/api/v1/tasks").json()} == before
