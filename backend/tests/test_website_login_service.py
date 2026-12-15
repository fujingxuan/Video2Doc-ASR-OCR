from __future__ import annotations

from types import SimpleNamespace

from app.providers.website_auth import CookieBundle
from app.services import website_login


def test_failed_task_continue_confirms_manual_signin_before_retry(monkeypatch):
    source = "https://www.youtube.com/watch?v=test"
    service = website_login.WebsiteLoginService(SimpleNamespace())
    monkeypatch.setattr(service, "_task", lambda _id: SimpleNamespace(source=source, status="FAILED"))
    events = []
    bundle = CookieBundle(({"domain": ".youtube.com", "name": "test", "value": "test"},))

    async def capture(url, *, confirmed=False):
        assert url == source and confirmed
        events.append("confirmed")
        return bundle

    manager = SimpleNamespace(capture=capture, remember=lambda *_: events.append("saved"))
    monkeypatch.setattr(website_login, "website_login_manager", manager)
    monkeypatch.setattr(website_login, "TaskService", lambda *_: SimpleNamespace(
        retry=lambda task_id: events.append(("retry", task_id))))
    coroutine = service.resume(4)
    try:
        try:
            coroutine.send(None)
        except StopIteration as done:
            assert "队列" in done.value["message"]
        else:
            raise AssertionError("Controlled resume unexpectedly needed I/O")
    finally:
        coroutine.close()
    assert events == ["confirmed", "saved", ("retry", 4)]
