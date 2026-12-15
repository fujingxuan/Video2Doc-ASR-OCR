from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import __version__
from app.db.session import SessionLocal, get_db
from app.models import AppSetting
from app.providers.bilibili import BilibiliVideoSource
from app.providers.web_preview import preview_web
from app.schemas.api import (
    BilibiliPreviewRead,
    BilibiliPreviewRequest,
    Capability,
    CacheClearRequest,
    GatewayCreate,
    GatewayHealthRead,
    GatewayModelCreate,
    GatewayModelRead,
    GatewayModelUpdate,
    GatewayRead,
    GatewayType,
    GatewayUpdate,
    HealthRead,
    ModelCreate,
    ModelHealthRead,
    ModelRead,
    ModelUpdate,
    ProfileCreate,
    ProfileRead,
    ProfileUpdate,
    QueueStatus,
    SettingsRead,
    SettingsUpdate,
    TaskBatchCreate,
    TaskDetail,
    TaskPage,
    TaskRead,
    TaskUpdate,
)
from app.services.catalog import CatalogService
from app.services.cache import TaskCacheService
from app.services.gateways import GatewayService
from app.services.settings import SettingsService
from app.services.website_login import WebsiteLoginService
from app.services.system import (
    launch_subtitle_cleaner,
    media_tool_status,
    select_media_files,
    select_output_directory,
    select_subtitle_file,
)
from app.services.tasks import TaskService
from app.services.events import paged_event_stream
from app.services.review import TaskReviewService
from app.services.manual_review import ManualDraftInput, ManualReviewService, ManualSubmitInput
from app.services.uploads import create_uploaded_audio_tasks
from app.workers.queue import queue_worker


router = APIRouter()


@router.post("/media/preview", tags=["media"])
async def preview_media(payload: BilibiliPreviewRequest, request: Request,
                        start: int = Query(default=1, ge=1, le=100000), collection: bool = False,
                        session: Session = Depends(get_db)) -> dict:
    return await preview_web(payload.source, start, session.get(AppSetting, 1), request.is_disconnected, collection=collection)


@router.post("/media/bilibili/preview", response_model=BilibiliPreviewRead, tags=["media"])
async def preview_bilibili(
    payload: BilibiliPreviewRequest, session: Session = Depends(get_db),
) -> dict:
    settings = session.get(AppSetting, 1)
    return await BilibiliVideoSource(
        cookies_file=settings.ytdlp_cookies_file if settings else None,
    ).preview(payload.source)


@router.get("/gateways", response_model=list[GatewayRead], tags=["gateways"])
def list_gateways(
    gateway_type: GatewayType | None = Query(default=None), session: Session = Depends(get_db)
) -> list[GatewayRead]:
    return GatewayService(session).list_gateways(gateway_type.value if gateway_type else None)


@router.post(
    "/gateways", response_model=GatewayRead, status_code=status.HTTP_201_CREATED, tags=["gateways"]
)
def create_gateway(payload: GatewayCreate, session: Session = Depends(get_db)) -> GatewayRead:
    return GatewayService(session).create_gateway(payload)


@router.get("/gateways/{gateway_id}", response_model=GatewayRead, tags=["gateways"])
def get_gateway(gateway_id: int, session: Session = Depends(get_db)) -> GatewayRead:
    return GatewayService(session).get_gateway(gateway_id)


@router.put("/gateways/{gateway_id}", response_model=GatewayRead, tags=["gateways"])
def update_gateway(
    gateway_id: int, payload: GatewayUpdate, session: Session = Depends(get_db)
) -> GatewayRead:
    return GatewayService(session).update_gateway(gateway_id, payload)


@router.delete("/gateways/{gateway_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["gateways"])
def delete_gateway(gateway_id: int, session: Session = Depends(get_db)) -> Response:
    GatewayService(session).delete_gateway(gateway_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/gateways/{gateway_id}/health", response_model=GatewayHealthRead, tags=["gateways"])
async def check_gateway_health(
    gateway_id: int, session: Session = Depends(get_db)
) -> GatewayHealthRead:
    return await GatewayService(session).health(gateway_id)


@router.post(
    "/gateways/{gateway_id}/discover", response_model=list[GatewayModelRead], tags=["gateways"]
)
async def discover_models(
    gateway_id: int, session: Session = Depends(get_db)
) -> list[GatewayModelRead]:
    return await GatewayService(session).discover(gateway_id)


@router.get("/gateway-models", response_model=list[GatewayModelRead], tags=["gateways"])
def list_gateway_models(
    gateway_id: int | None = Query(default=None),
    gateway_type: GatewayType | None = Query(default=None),
    session: Session = Depends(get_db),
) -> list[GatewayModelRead]:
    return GatewayService(session).list_models(
        gateway_id=gateway_id, gateway_type=gateway_type.value if gateway_type else None
    )


@router.post(
    "/gateway-models",
    response_model=GatewayModelRead,
    status_code=status.HTTP_201_CREATED,
    tags=["gateways"],
)
def create_gateway_model(
    payload: GatewayModelCreate, session: Session = Depends(get_db)
) -> GatewayModelRead:
    return GatewayService(session).create_model(payload)


@router.put("/gateway-models/{model_id}", response_model=GatewayModelRead, tags=["gateways"])
def update_gateway_model(
    model_id: int, payload: GatewayModelUpdate, session: Session = Depends(get_db)
) -> GatewayModelRead:
    return GatewayService(session).update_model(model_id, payload)


@router.post(
    "/gateway-models/{model_id}/health",
    response_model=ModelHealthRead,
    tags=["gateways"],
)
async def check_gateway_model_health(
    model_id: int, session: Session = Depends(get_db)
) -> ModelHealthRead:
    return await GatewayService(session).health_model(model_id)


@router.delete(
    "/gateway-models/{model_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["gateways"]
)
def delete_gateway_model(model_id: int, session: Session = Depends(get_db)) -> Response:
    GatewayService(session).delete_model(model_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/health", response_model=HealthRead, tags=["system"])
def health(session: Session = Depends(get_db)) -> HealthRead:
    session.execute(text("SELECT 1"))
    return HealthRead(
        status="ok",
        service="video2doc-backend",
        version=__version__,
        database="ok",
        queue_worker="running" if queue_worker.running else "stopped",
    )


@router.get("/models/capabilities", response_model=list[Capability], tags=["models"])
def list_capabilities() -> list[Capability]:
    return list(Capability)


@router.get("/models", response_model=list[ModelRead], tags=["models"])
def list_models(
    capability: Capability | None = Query(default=None), session: Session = Depends(get_db)
) -> list[ModelRead]:
    return CatalogService(session).list_models(capability.value if capability else None)


@router.post(
    "/models", response_model=ModelRead, status_code=status.HTTP_201_CREATED, tags=["models"]
)
def create_model(payload: ModelCreate, session: Session = Depends(get_db)) -> ModelRead:
    return CatalogService(session).create_model(payload)


@router.get("/models/{model_id}", response_model=ModelRead, tags=["models"])
def get_model(model_id: int, session: Session = Depends(get_db)) -> ModelRead:
    return CatalogService(session).get_model(model_id)


@router.post("/models/{model_id}/health", response_model=ModelHealthRead, tags=["models"])
async def check_model_health(
    model_id: int, session: Session = Depends(get_db)
) -> ModelHealthRead:
    return await CatalogService(session).health(model_id)


@router.put("/models/{model_id}", response_model=ModelRead, tags=["models"])
def update_model(
    model_id: int, payload: ModelUpdate, session: Session = Depends(get_db)
) -> ModelRead:
    return CatalogService(session).update_model(model_id, payload)


@router.delete("/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["models"])
def delete_model(model_id: int, session: Session = Depends(get_db)) -> Response:
    CatalogService(session).delete_model(model_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/profiles", response_model=list[ProfileRead], tags=["profiles"])
def list_profiles(session: Session = Depends(get_db)) -> list[ProfileRead]:
    return CatalogService(session).list_profiles()


@router.post(
    "/profiles", response_model=ProfileRead, status_code=status.HTTP_201_CREATED, tags=["profiles"]
)
def create_profile(payload: ProfileCreate, session: Session = Depends(get_db)) -> ProfileRead:
    return CatalogService(session).create_profile(payload)


@router.get("/profiles/{profile_id}", response_model=ProfileRead, tags=["profiles"])
def get_profile(profile_id: int, session: Session = Depends(get_db)) -> ProfileRead:
    return CatalogService(session).get_profile(profile_id)


@router.put("/profiles/{profile_id}", response_model=ProfileRead, tags=["profiles"])
def update_profile(
    profile_id: int, payload: ProfileUpdate, session: Session = Depends(get_db)
) -> ProfileRead:
    return CatalogService(session).update_profile(profile_id, payload)


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["profiles"])
def delete_profile(profile_id: int, session: Session = Depends(get_db)) -> Response:
    CatalogService(session).delete_profile(profile_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/settings", response_model=SettingsRead, tags=["settings"])
def get_settings(session: Session = Depends(get_db)) -> SettingsRead:
    return SettingsService(session).get()


@router.put("/settings", response_model=SettingsRead, tags=["settings"])
def update_settings(payload: SettingsUpdate, session: Session = Depends(get_db)) -> SettingsRead:
    return SettingsService(session).update(payload)


@router.get("/system/status", response_model=dict, tags=["system"])
def system_status(session: Session = Depends(get_db)) -> dict:
    settings = SettingsService(session).entity()
    return media_tool_status(settings)


@router.post("/system/select-media", response_model=dict, tags=["system"])
def select_media() -> dict[str, list[str]]:
    return {"paths": select_media_files()}


@router.post("/system/select-subtitle", response_model=dict, tags=["system"])
def select_subtitle() -> dict[str, str | None]:
    return {"path": select_subtitle_file()}


@router.post("/system/subtitle-cleaner", status_code=204, tags=["system"])
def open_subtitle_cleaner(request: Request) -> Response:
    """Launch only the bundled companion. The browser supplies no file or executable path."""
    from app.core.config import get_settings
    from app.core.errors import AppError

    origin = request.headers.get("origin")
    local = {"127.0.0.1", "::1", "localhost"}
    if (
        not request.client or request.client.host not in local
        or request.url.hostname not in local
        or request.headers.get("x-video2doc-action") != "open-subtitle-cleaner"
        or origin not in {str(request.base_url).rstrip("/"), *get_settings().cors_origins}
    ):
        raise AppError("请从本机 Video2Doc 窗口打开字幕清洗。", status_code=403)
    launch_subtitle_cleaner()
    return Response(status_code=204)


@router.post("/system/select-output-directory", response_model=dict, tags=["system"])
def select_export_directory() -> dict[str, str | None]:
    return {"path": select_output_directory()}


@router.post("/system/cache/clear", response_model=dict, tags=["system"])
def clear_task_cache(
    payload: CacheClearRequest,
    session: Session = Depends(get_db),
) -> dict:
    return TaskCacheService(session).clear(None if payload.all_tasks else payload.task_ids)


@router.post("/system/shutdown", response_model=dict, tags=["system"])
def shutdown_application(request: Request) -> dict[str, str]:
    callback = getattr(request.app.state, "request_shutdown", None)
    if not callable(callback):
        from app.core.errors import ConflictError

        raise ConflictError("This development server is not managed by the Windows launcher")
    callback()
    return {"status": "shutting_down"}


@router.post(
    "/tasks", response_model=list[TaskRead], status_code=status.HTTP_201_CREATED, tags=["tasks"]
)
def create_tasks(payload: TaskBatchCreate, session: Session = Depends(get_db)) -> list[TaskRead]:
    return TaskService(session, queue_worker).create_batch(payload)


@router.get("/tasks", response_model=list[TaskRead], tags=["tasks"])
def list_tasks(
    status_filter: str | None = Query(default=None, alias="status"),
    session: Session = Depends(get_db),
) -> list[TaskRead]:
    return TaskService(session).list(status_filter)


def task_page_query(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    search: str = Query(default="", max_length=200),
    trashed: bool = Query(default=False),
) -> dict:
    return {"offset": offset, "limit": limit, "status": status_filter,
            "search": search, "trashed": trashed}


@router.get("/tasks/page", response_model=TaskPage, tags=["tasks"])
def task_page(query: dict = Depends(task_page_query), session: Session = Depends(get_db)) -> TaskPage:
    return TaskService(session).page(**query)


@router.post("/tasks/trash/purge-expired", response_model=dict, tags=["tasks"])
def purge_expired_tasks(session: Session = Depends(get_db)) -> dict:
    return TaskService(session, queue_worker).purge_expired()


@router.post("/tasks/upload-audio", response_model=list[TaskRead], status_code=201, tags=["tasks"])
def upload_audio(
    files: list[UploadFile] = File(...), configuration: str = Form("{}"),
    session: Session = Depends(get_db),
) -> list[TaskRead]:
    return create_uploaded_audio_tasks(files, configuration, session, queue_worker)


@router.get("/tasks/{task_id}/manual-review", response_model=dict, tags=["tasks"])
def manual_review(task_id: int, session: Session = Depends(get_db)) -> dict:
    return ManualReviewService(session).get(task_id)


@router.put("/tasks/{task_id}/manual-review", response_model=dict, tags=["tasks"])
def save_manual_review(
    task_id: int, payload: ManualDraftInput, session: Session = Depends(get_db),
) -> dict:
    return ManualReviewService(session).save(task_id, payload)


@router.get("/tasks/{task_id}/manual-review/draft", tags=["tasks"])
def download_manual_draft(task_id: int, session: Session = Depends(get_db)) -> PlainTextResponse:
    draft = ManualReviewService(session).get(task_id)
    return PlainTextResponse(
        draft["original_text"], media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="task-{task_id}-draft.md"'},
    )


@router.post("/tasks/{task_id}/manual-review/submit", response_model=dict, tags=["tasks"])
def submit_manual_review(
    task_id: int, payload: ManualSubmitInput, session: Session = Depends(get_db),
) -> dict:
    return ManualReviewService(session, queue_worker).submit(task_id, payload)


@router.get("/tasks/{task_id}", response_model=TaskDetail, tags=["tasks"])
def get_task(task_id: int, session: Session = Depends(get_db)) -> TaskDetail:
    return TaskService(session).get(task_id)


@router.put("/tasks/{task_id}", response_model=TaskRead, tags=["tasks"])
def update_task(
    task_id: int,
    payload: TaskUpdate,
    session: Session = Depends(get_db),
) -> TaskRead:
    return TaskService(session, queue_worker).update(task_id, payload)


@router.delete("/tasks/{task_id}", response_model=TaskRead, tags=["tasks"])
def delete_task(task_id: int, session: Session = Depends(get_db)) -> TaskRead:
    return TaskService(session, queue_worker).delete(task_id)


@router.post("/tasks/{task_id}/restore", response_model=TaskRead, tags=["tasks"])
def restore_task(task_id: int, session: Session = Depends(get_db)) -> TaskRead:
    return TaskService(session, queue_worker).restore(task_id)


@router.delete("/tasks/{task_id}/permanent", response_model=dict, tags=["tasks"])
def purge_task(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session, queue_worker).purge(task_id)


@router.get("/tasks/{task_id}/review", response_model=dict, tags=["tasks"])
def review_task(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskReviewService(session).get(task_id)


@router.get("/tasks/{task_id}/review/diff", tags=["tasks"])
def review_task_diff(task_id: int, session: Session = Depends(get_db)) -> PlainTextResponse:
    return PlainTextResponse(
        TaskReviewService(session).get(task_id)["diff"],
        headers={"Content-Disposition": f'attachment; filename="task-{task_id}.diff"'},
    )


@router.get("/tasks/{task_id}/snapshot", response_model=dict, tags=["tasks"])
def get_task_snapshot(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).snapshot(task_id)


@router.get("/tasks/{task_id}/media", response_model=dict, tags=["tasks"])
def get_task_media(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).media(task_id)


@router.get("/tasks/{task_id}/transcript", response_model=dict, tags=["tasks"])
def get_task_transcript(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).transcript(task_id)


@router.get("/tasks/{task_id}/artifacts", response_model=list[dict], tags=["tasks"])
def get_task_artifacts(task_id: int, session: Session = Depends(get_db)) -> list[dict]:
    return TaskService(session).artifacts(task_id)


@router.get("/tasks/{task_id}/frames", response_model=dict, tags=["tasks"])
def get_task_frames(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).frames(task_id)


@router.get("/tasks/{task_id}/ocr", response_model=dict, tags=["tasks"])
def get_task_ocr(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).ocr(task_id)


@router.get("/tasks/{task_id}/timeline", response_model=dict, tags=["tasks"])
def get_task_timeline(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).fusion(task_id)


@router.get("/tasks/{task_id}/document", response_model=dict, tags=["tasks"])
def get_task_document(task_id: int, session: Session = Depends(get_db)) -> dict:
    return TaskService(session).document(task_id)


@router.get("/tasks/{task_id}/markdown", tags=["tasks"])
def get_task_markdown(
    task_id: int,
    session: Session = Depends(get_db),
) -> PlainTextResponse:
    return PlainTextResponse(
        TaskService(session).markdown(task_id),
        media_type="text/markdown; charset=utf-8",
    )


@router.post("/tasks/{task_id}/audio/copy", response_model=dict, tags=["tasks"])
def copy_task_audio(task_id: int, session: Session = Depends(get_db)) -> dict[str, str]:
    return TaskService(session).copy_audio(task_id)


@router.post("/tasks/{task_id}/open/{target}", response_model=dict, tags=["tasks"])
def open_task_target(
    task_id: int,
    target: str,
    session: Session = Depends(get_db),
) -> dict[str, str]:
    return TaskService(session).open_target(task_id, target)


@router.get("/tasks/{task_id}/artifacts/{artifact_path:path}", tags=["tasks"])
def get_task_artifact(
    task_id: int, artifact_path: str, session: Session = Depends(get_db)
) -> FileResponse:
    path = TaskService(session).artifact_path(task_id, artifact_path)
    return FileResponse(path, filename=path.name)


@router.post("/tasks/{task_id}/cancel", response_model=TaskRead, tags=["tasks"])
def cancel_task(task_id: int, session: Session = Depends(get_db)) -> TaskRead:
    return TaskService(session, queue_worker).cancel(task_id)


@router.post("/tasks/{task_id}/pause", response_model=TaskRead, tags=["tasks"])
def pause_download(task_id: int, session: Session = Depends(get_db)) -> TaskRead:
    return TaskService(session, queue_worker).pause_download(task_id)


@router.post("/tasks/{task_id}/retry", response_model=TaskRead, tags=["tasks"])
def retry_task(task_id: int, session: Session = Depends(get_db)) -> TaskRead:
    return TaskService(session, queue_worker).retry(task_id)


@router.get("/tasks/{task_id}/website-login", response_model=dict, tags=["tasks"])
def website_login_status(task_id: int, session: Session = Depends(get_db)) -> dict:
    return WebsiteLoginService(session).status(task_id)


@router.post("/tasks/{task_id}/website-login", response_model=dict, tags=["tasks"])
async def open_website_login(task_id: int, session: Session = Depends(get_db)) -> dict:
    return await WebsiteLoginService(session).open(task_id)


@router.post("/tasks/{task_id}/website-login/continue", response_model=dict, tags=["tasks"])
async def continue_website_login(task_id: int, session: Session = Depends(get_db)) -> dict:
    return await WebsiteLoginService(session).resume(task_id)


@router.get("/queue", response_model=QueueStatus, tags=["queue"])
def queue_status(session: Session = Depends(get_db)) -> QueueStatus:
    return TaskService(session).queue_status()


async def event_stream() -> AsyncIterator[str]:
    previous = ""
    while True:
        with SessionLocal() as session:
            payload = {
                "queue": TaskService(session).queue_status().model_dump(),
                "tasks": [item.model_dump(mode="json") for item in TaskService(session).list()],
            }
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
        if serialized != previous:
            yield f"event: state\ndata: {serialized}\n\n"
            previous = serialized
        else:
            yield ": keep-alive\n\n"
        await asyncio.sleep(1.0)


@router.get("/events", tags=["queue"])
def events() -> StreamingResponse:
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/events/pages", tags=["queue"])
def page_events(query: dict = Depends(task_page_query)) -> StreamingResponse:
    return StreamingResponse(
        paged_event_stream(**query), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
