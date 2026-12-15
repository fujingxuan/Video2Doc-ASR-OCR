from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, PipelineError
from app.models import Task
from app.providers.website_auth import website_login_manager
from app.services.tasks import TaskService
from app.workers.queue import queue_worker

logger = logging.getLogger(__name__)

class WebsiteLoginService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _task(self, task_id: int) -> Task:
        task = self.session.get(Task, task_id)
        if task is None or task.deleted_at is not None:
            raise NotFoundError("Task", task_id)
        if task.source_type != "URL":
            raise ConflictError("本地文件任务不需要网站登录")
        return task

    def status(self, task_id: int) -> dict:
        return website_login_manager.status(self._task(task_id).source)

    async def open(self, task_id: int) -> dict:
        source = self._task(task_id).source
        try:
            await website_login_manager.open(source)
        except PipelineError as exc:
            logger.warning("Website login window failed: %s", exc.code, exc_info=True)
            raise ConflictError(exc.user_message) from exc
        except OSError as exc:
            logger.warning("Could not launch website login browser", exc_info=True)
            raise ConflictError("无法打开专用登录窗口，请检查 Edge / Chrome 安装或配置 Cookie 文件") from exc
        return website_login_manager.status(source)

    async def resume(self, task_id: int) -> dict:
        task = self._task(task_id)
        source = task.source
        if task.status == "PROCESSING":
            website_login_manager.signal(source)
            return {"message": "正在重新检查登录状态，验证成功后自动继续原任务"}
        if task.status not in {"FAILED", "INTERRUPTED"}:
            raise ConflictError("请等待当前任务完成，或在失败任务中继续登录")
        try:
            bundle = await website_login_manager.capture(source, confirmed=True)
        except PipelineError as exc:
            raise ConflictError(exc.user_message) from exc
        bundle = bundle or website_login_manager.cached(source)
        if bundle is None:
            raise ConflictError("尚未取得该网站的登录状态，请先在专用窗口完成登录或验证")
        website_login_manager.remember(source, bundle)
        TaskService(self.session, queue_worker).retry(task_id)
        return {"message": "已读取网站登录状态，原任务已重新加入队列"}
