from __future__ import annotations

import json
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import pytest

from app.core.errors import PipelineError
from app.core.secrets import SecretStorageError
from app.providers import website_auth as auth
from app.providers.process import ProcessResult
from app.providers.ytdlp_options import authentication_options, resolve_cookie_file


SOURCE = "https://www.youtube.com/watch?v=example"
COOKIE = {"name": "LOGIN_INFO", "value": "private-session-value", "domain": ".youtube.com",
          "path": "/", "secure": True, "httpOnly": True, "expires": -1}
BUNDLE = auth.CookieBundle((COOKIE,), "Browser user agent")
COMMAND = ["yt-dlp", "--dump-single-json", "--no-playlist", SOURCE]


def login_error(detail="Sign in to confirm you’re not a bot"):
    return PipelineError("PROCESS_FAILED", "Download failed", technical_detail=detail)


def encrypted_store(monkeypatch):
    payloads = {}

    def protect(value):
        key = f"ciphertext-{len(payloads)}"
        payloads[key] = value
        return key

    monkeypatch.setattr(auth, "protect_secret", protect)
    monkeypatch.setattr(auth, "reveal_secret", lambda value: payloads[value])
    return payloads


class Runner:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def run(self, args, **kwargs):
        self.calls.append(list(args))
        self.handler(list(args))
        return ProcessResult(tuple(args), 0, ('{"title":"Video"}',), (), 0,
                             Path("stdout.log"), Path("stderr.log"))


def options(tmp_path):
    return {"cwd": tmp_path, "log_dir": tmp_path, "log_name": "metadata",
            "timeout_seconds": 60, "cancel_check": lambda: False}


@pytest.mark.parametrize(("source", "expected"), [
    (SOURCE, "youtube.com"), ("https://youtu.be/example", "youtube.com"),
    ("https://b23.tv/example", "bilibili.com"),
    ("https://xhslink.com/example", "xiaohongshu.com"),
    ("https://v.douyin.com/example", "douyin.com"),
    ("https://www.example.org/video", "example.org"),
    ("https://youtube.com.attacker.test/video", "youtube.com.attacker.test"),
])
def test_sites_and_short_links_have_scoped_login_identity(source, expected):
    assert auth.site_host(source) == expected


@pytest.mark.parametrize("source", ["file:///etc/passwd", "javascript:alert(1)",
                                     "https://user:password@example.com/video"])
def test_login_rejects_non_web_and_embedded_credentials(source):
    with pytest.raises(PipelineError):
        auth.site_host(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_login", [False, True])
async def test_bilibili_login_brings_official_page_in_front_of_extension_tab(tmp_path, monkeypatch, existing_login):
    from urllib.parse import parse_qs, urlsplit

    source = "https://www.bilibili.com/video/BV1CKs36NE24"
    manager = auth.WebsiteLoginManager(tmp_path)
    browser = auth.LoginBrowser(source, "ws://127.0.0.1:1/devtools/browser/test")
    manager._browsers["bilibili.com"] = browser
    targets = [{"type": "page", "targetId": "welcome", "url": "https://example.org/welcome"}]
    if existing_login:
        targets.append({"type": "page", "targetId": "passport", "url": "https://passport.bilibili.com/login"})
    created = []
    activated = []

    async def cdp(_browser, method, params=None):
        if method == "Target.getTargets":
            return {"targetInfos": targets}
        if method == "Target.createTarget":
            created.append(params["url"])
            return {"targetId": "passport"}
        if method == "Target.activateTarget":
            activated.append(params["targetId"])
        return {}

    monkeypatch.setattr(manager, "_cdp", cdp)
    assert await manager.open(source) is browser
    assert activated == ["passport"]
    if existing_login:
        assert not created
    else:
        url, = created
        assert urlsplit(url).netloc == "passport.bilibili.com"
        assert parse_qs(urlsplit(url).query)["gourl"] == [source]


@pytest.mark.parametrize(("detail", "metadata", "expected"), [
    ("Sign in to confirm you’re not a bot", False, True),
    ("请先登录后查看视频", False, True),
    ("verify you are human", False, True),
    ("HTTP Error 403: Forbidden", True, True),
    ("HTTP Error 403: Forbidden", False, False),
    ("HTTP Error 429: Too Many Requests. Use --cookies", True, False),
    ("Unsupported URL: https://example.com/login?redirect=foo", True, False),
    ("This video is DRM protected. Please log in", True, False),
])
def test_auth_recovery_does_not_retry_rate_limits_drm_or_stale_cdn_urls(detail, metadata, expected):
    assert auth.is_auth_error(login_error(detail), metadata=metadata) is expected


def test_cookie_cache_is_site_scoped_and_os_encrypted(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    extra = (
        {**COOKIE, "domain": ".google.com", "name": "other-account"},
        {**COOKIE, "domain": ".youtube.com.attacker.test"},
        {**COOKIE, "domain": ".com"},
        {**COOKIE, "expires": time.time() - 60},
        {**COOKIE, "name": "injected\nname"},
    )
    manager.remember(SOURCE, auth.CookieBundle((COOKIE, *extra)))
    saved = manager._path(SOURCE).read_text(encoding="utf-8")
    assert "private-session-value" not in saved
    assert "other-account" not in saved
    assert auth.WebsiteLoginManager(tmp_path).cached(SOURCE).cookies == (COOKIE,)
    assert manager.cached("https://example.com/video") is None
    assert "private-session-value" not in json.dumps(manager.status(SOURCE))


def test_without_os_encryption_credentials_stay_only_in_memory(monkeypatch, tmp_path):
    def unavailable(value):
        raise SecretStorageError("Unavailable")

    monkeypatch.setattr(auth, "protect_secret", unavailable)
    manager = auth.WebsiteLoginManager(tmp_path)
    manager.remember(SOURCE, BUNDLE)
    assert manager.cached(SOURCE).cookies == BUNDLE.cookies
    assert not manager._path(SOURCE).exists()


def test_temporary_cookie_file_preserves_session_and_secure_flags_and_is_removed(tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path)
    with manager.cookie_file(BUNDLE) as path:
        jar = MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        cookie, = jar
        assert cookie.value == COOKIE["value"]
        assert cookie.secure and cookie.expires is None
        assert cookie.has_nonstandard_attr("HTTPOnly")
    assert not Path(path).exists()
    assert not list((tmp_path / "temporary").iterdir())


def test_http_subtitle_fallback_preserves_cookie_domain_and_secure_scope(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    manager.remember(SOURCE, BUNDLE)
    jar = manager.request_cookies(SOURCE)
    own_site = Request(SOURCE)
    jar.add_cookie_header(own_site)
    assert COOKIE["value"] in own_site.get_header("Cookie")
    for target in ("https://youtube.com.attacker.test/video", "http://www.youtube.com/video"):
        foreign = Request(target)
        jar.add_cookie_header(foreign)
        assert foreign.get_header("Cookie") is None


@pytest.mark.asyncio
async def test_cached_login_is_used_before_anonymous_request_and_plaintext_is_cleaned(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    manager.remember(SOURCE, BUNDLE)
    captured = []

    def success(args):
        path = args[args.index("--cookies") + 1]
        captured.append(path)
        assert COOKIE["value"] in Path(path).read_text()
        assert args[args.index("--user-agent") + 1] == BUNDLE.user_agent

    runner = Runner(success)
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=True,
                                          progress=lambda *_: None, manager=manager)
    result = await wrapped.run(COMMAND, **options(tmp_path))
    assert len(runner.calls) == 1
    assert not Path(captured[0]).exists()
    assert COOKIE["value"] not in str(result.args)


@pytest.mark.asyncio
async def test_locked_browser_falls_back_and_imported_cookies_are_filtered(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    monkeypatch.setattr(manager, "browser_candidates", lambda: ["edge", "firefox"])

    def handle(args):
        if "--cookies-from-browser" not in args:
            raise login_error()
        if args[args.index("--cookies-from-browser") + 1] == "edge":
            raise login_error("Could not copy Edge cookie database; locked or encrypted")
        path = Path(args[args.index("--cookies") + 1])
        path.write_text("# Netscape HTTP Cookie File\n"
                        ".youtube.com\tTRUE\t/\tTRUE\t\tLOGIN_INFO\tprivate-session-value\n"
                        ".example.com\tTRUE\t/\tTRUE\t\tunrelated\tother-private-value\n")

    runner = Runner(handle)
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=True,
                                          progress=lambda *_: None, manager=manager)
    await wrapped.run(COMMAND, **options(tmp_path))
    assert len(runner.calls) == 3
    assert len(manager.cached(SOURCE).cookies) == 1
    assert manager.cached(SOURCE).cookies[0]["name"] == "LOGIN_INFO"
    assert not list((tmp_path / "temporary").iterdir())


@pytest.mark.asyncio
async def test_interactive_login_automatically_resumes_same_operation(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    monkeypatch.setattr(manager, "browser_candidates", lambda: [])
    opened = []
    closed = []

    async def open_browser(source):
        opened.append(source)
        return auth.LoginBrowser(source, "ws://127.0.0.1:1/devtools/browser/test")

    async def capture(source):
        return BUNDLE

    async def close(source):
        closed.append(source)

    monkeypatch.setattr(manager, "open", open_browser)
    monkeypatch.setattr(manager, "capture", capture)
    monkeypatch.setattr(manager, "close", close)

    def handle(args):
        if "--cookies" not in args:
            raise login_error()

    runner = Runner(handle)
    messages = []
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=True,
                                          progress=lambda _, text: messages.append(text), manager=manager)
    result = await wrapped.run(COMMAND, **options(tmp_path))
    assert result.returncode == 0
    assert len(runner.calls) == 2 and opened == closed == [SOURCE]
    assert manager.cached(SOURCE).cookies[0]["value"] == COOKIE["value"]
    assert manager.cached(SOURCE).user_agent == BUNDLE.user_agent
    assert any("继续" in message for message in messages)
    assert all(COOKIE["value"] not in message for message in messages)


@pytest.mark.asyncio
async def test_disabled_automatic_login_never_reads_or_opens_browsers(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path)

    def unexpected(*args):
        raise AssertionError("Automatic login must be disabled")

    monkeypatch.setattr(manager, "browser_candidates", unexpected)
    monkeypatch.setattr(manager, "open", unexpected)
    runner = Runner(lambda args: (_ for _ in ()).throw(login_error()))
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=False,
                                          progress=lambda *_: None, manager=manager)
    with pytest.raises(PipelineError):
        await wrapped.run(COMMAND, **options(tmp_path))
    assert len(runner.calls) == 1


@pytest.mark.asyncio
async def test_cancellation_prevents_login_window_and_credentials_access(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path)
    runner = Runner(lambda _: pytest.fail("Cancelled tasks must not execute"))
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=True,
                                          progress=lambda *_: None, manager=manager)
    kwargs = {**options(tmp_path), "cancel_check": lambda: True}
    with pytest.raises(PipelineError) as result:
        await wrapped.run(COMMAND, **kwargs)
    assert result.value.code == "PROCESS_CANCELLED"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("contents", ["0\n/devtools/browser/id", "9222\n//attacker.test/session",
                                       "9222\n/devtools/browser/id?host=evil", "invalid"])
def test_login_debug_endpoint_is_restricted_to_local_browser(contents, tmp_path):
    path = tmp_path / "DevToolsActivePort"
    path.write_text(contents)
    assert auth.WebsiteLoginManager._browser_from_port_file(SOURCE, path) is None


@pytest.mark.asyncio
async def test_simultaneous_requests_share_one_login_window(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path)
    opened = []

    async def launch(source):
        opened.append(source)
        return auth.LoginBrowser(source, "ws://127.0.0.1:9222/devtools/browser/test")

    monkeypatch.setattr(manager, "_launch", launch)
    left, right = await auth.asyncio.gather(manager.open(SOURCE), manager.open(SOURCE))
    assert left is right and len(opened) == 1


def test_invalid_explicit_cookies_are_actionable_and_auto_mode_can_recover(monkeypatch, tmp_path):
    monkeypatch.delenv("VIDEO2DOC_YTDLP_COOKIES_FILE", raising=False)
    path = tmp_path / "cookies.txt"
    path.write_text('{"Cookie":"private-session-value"}')
    with pytest.raises(PipelineError) as result:
        resolve_cookie_file(str(path))
    assert result.value.code == "MEDIA_COOKIES_INVALID"
    assert COOKIE["value"] not in result.value.user_message
    assert authentication_options(SOURCE, cookies_file=str(path), allow_invalid=True) == []


def test_explicit_file_setting_takes_precedence_over_environment(monkeypatch, tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setenv("VIDEO2DOC_YTDLP_COOKIES_FILE", str(tmp_path / "missing.txt"))
    assert authentication_options(SOURCE, cookies_file=str(path)) == ["--cookies", str(path)]


@pytest.mark.asyncio
async def test_rotated_cookies_replace_cached_session_after_success(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path)
    manager.remember(SOURCE, BUNDLE)

    def rotate(args):
        path = Path(args[args.index("--cookies") + 1])
        path.write_text("# Netscape HTTP Cookie File\n"
                        ".youtube.com\tTRUE\t/\tTRUE\t\tLOGIN_INFO\tnew-private-value\n")

    wrapped = auth.AuthenticatedYtDlpRunner(Runner(rotate), SOURCE, enabled=True,
                                          progress=lambda *_: None, manager=manager)
    await wrapped.run(COMMAND, **options(tmp_path))
    assert manager.cached(SOURCE).cookies[0]["value"] == "new-private-value"
    assert manager.cached(SOURCE).user_agent == BUNDLE.user_agent


@pytest.mark.asyncio
async def test_login_browser_launch_is_isolated_and_local_only(monkeypatch, tmp_path):
    executable = tmp_path / "browser.exe"
    executable.touch()
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    monkeypatch.setattr(auth, "_browser_executable", lambda: executable)
    captured = []

    async def launch(*args, **kwargs):
        captured.extend(args)
        profile = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--user-data-dir=")))
        (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n")
        return SimpleNamespace(returncode=None)

    monkeypatch.setattr(auth.asyncio, "create_subprocess_exec", launch)
    async def cdp(_browser, _method):
        return {"userAgent": "Browser"}

    monkeypatch.setattr(manager, "_cdp", cdp)
    browser = await manager._launch_debug(SOURCE)
    assert browser.websocket_url == "ws://127.0.0.1:9222/devtools/browser/test"
    assert "--remote-debugging-address=127.0.0.1" in captured
    assert "--remote-debugging-port=0" in captured
    assert SOURCE == captured[-1]
    assert all("disable-web-security" not in argument for argument in captured)
    profile = Path(next(arg.split("=", 1)[1] for arg in captured if arg.startswith("--user-data-dir=")))
    assert profile.is_relative_to(manager.root)


def complete_without_io(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coroutine.close()
    pytest.fail("Controlled check unexpectedly requested asynchronous I/O")


def test_google_login_uses_ordinary_browser_without_debugger(monkeypatch, tmp_path):
    executable = tmp_path / "msedge.exe"
    executable.touch()
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    monkeypatch.setattr(auth, "_browser_executable", lambda: executable)
    calls = []

    async def launch(*arguments, **_kwargs):
        calls.append(arguments)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(auth.asyncio, "create_subprocess_exec", launch)
    browser = complete_without_io(manager._launch(SOURCE))
    manager._browsers[auth.site_host(SOURCE)] = browser
    assert browser.manual and browser.websocket_url == ""
    assert browser.profile.is_relative_to(manager.root)
    assert calls[0][-1] == SOURCE
    assert not any("remote-debugging" in value or "enable-automation" in value for value in calls[0])
    assert manager.status(SOURCE)["state"] == "waiting"
    manager.signal(SOURCE)
    assert browser.wake.is_set()


def test_manual_login_is_not_inspected_before_user_continues(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    browser = auth.LoginBrowser(SOURCE, "", manual=True)
    manager._browsers[auth.site_host(SOURCE)] = browser
    monkeypatch.setattr(manager, "_cdp", lambda *_args: pytest.fail("Sign-in must remain manual"))
    assert complete_without_io(manager.capture(SOURCE)) is None
    assert browser.manual


def test_closed_manual_window_can_be_reopened(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    host = auth.site_host(SOURCE)
    old = auth.LoginBrowser(SOURCE, "", process=SimpleNamespace(returncode=0), manual=True)
    new = auth.LoginBrowser(SOURCE, "", manual=True)
    manager._browsers[host] = old
    manager._opening[host] = SimpleNamespace(done=lambda: True)

    async def shield(_pending):
        return new

    monkeypatch.setattr(auth.asyncio, "shield", shield)
    assert complete_without_io(manager.open(SOURCE)) is new
    assert manager._browsers[host] is new


def test_confirmed_manual_login_flushes_only_owned_profile_then_captures(monkeypatch, tmp_path):
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    profile = manager._profile(SOURCE, manual=True)
    executable = tmp_path / "msedge.exe"
    events = []

    class ManualProcess:
        returncode = None
        pid = 123

        async def wait(self):
            self.returncode = 0
            events.append("flushed")
            return 0

    browser = auth.LoginBrowser(SOURCE, "", process=ManualProcess(), manual=True,
                                profile=profile, executable=executable)
    manager._browsers[auth.site_host(SOURCE)] = browser

    def close_owned(pid):
        assert pid == 123
        events.append("close-owned-window")
        return 1

    async def wait_for(awaitable, _timeout):
        return await awaitable

    async def sleep(_seconds):
        pass

    async def attach(source, *, profile, initial_url):
        assert source == SOURCE and profile == browser.profile and initial_url == "about:blank"
        events.append("attach-after-sign-in")
        return auth.LoginBrowser(SOURCE, "ws://127.0.0.1:9222/devtools/browser/test")

    async def cdp(_browser, method):
        events.append(method)
        return {"cookies": [COOKIE]} if method == "Storage.getCookies" else {"userAgent": "Browser"}

    monkeypatch.setattr(auth, "_close_owned_browser_windows", close_owned)
    monkeypatch.setattr(auth.asyncio, "wait_for", wait_for)
    monkeypatch.setattr(auth.asyncio, "sleep", sleep)
    monkeypatch.setattr(manager, "_launch_debug", attach)
    monkeypatch.setattr(manager, "_cdp", cdp)
    bundle = complete_without_io(manager.capture(SOURCE, confirmed=True))
    assert bundle.cookies[0]["value"] == COOKIE["value"]
    assert events[:3] == ["close-owned-window", "flushed", "attach-after-sign-in"]
    assert events[3:] == ["Storage.getCookies", "Browser.getVersion"]
    assert not browser.manual


def test_exited_browser_launcher_with_live_endpoint_is_accepted(monkeypatch, tmp_path):
    executable = tmp_path / "msedge.exe"
    executable.touch()
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    monkeypatch.setattr(auth, "_browser_executable", lambda: executable)

    async def launch(*arguments, **_kwargs):
        profile = Path(next(value.split("=", 1)[1] for value in arguments
                            if value.startswith("--user-data-dir=")))
        (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser/live\n")
        return SimpleNamespace(returncode=0)

    async def cdp(_browser, _method):
        return {"userAgent": "Browser"}

    monkeypatch.setattr(auth.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(manager, "_cdp", cdp)
    browser = complete_without_io(manager._launch_debug(SOURCE))
    assert browser.process is None
    assert browser.websocket_url.endswith("/devtools/browser/live")


def test_manual_login_confirmation_resumes_original_download(monkeypatch, tmp_path):
    encrypted_store(monkeypatch)
    manager = auth.WebsiteLoginManager(tmp_path / "auth")
    monkeypatch.setattr(manager, "browser_candidates", lambda: [])
    browser = auth.LoginBrowser(SOURCE, "", manual=True)
    browser.wake.set()
    confirmed_calls = []

    async def open_browser(_source):
        return browser

    async def capture(_source, *, confirmed=False):
        confirmed_calls.append(confirmed)
        assert confirmed
        browser.manual = False
        return BUNDLE

    async def close(_source):
        pass

    def handle(arguments):
        if "--cookies" not in arguments:
            raise login_error()

    monkeypatch.setattr(manager, "open", open_browser)
    monkeypatch.setattr(manager, "capture", capture)
    monkeypatch.setattr(manager, "close", close)
    runner = Runner(handle)
    wrapped = auth.AuthenticatedYtDlpRunner(runner, SOURCE, enabled=True,
                                          progress=lambda *_: None, manager=manager)
    result = complete_without_io(wrapped.run(COMMAND, **options(tmp_path)))
    assert result.returncode == 0 and len(runner.calls) == 2
    assert confirmed_calls == [True]


@pytest.mark.skipif(auth.os.name != "nt", reason="Windows window ownership")
def test_closing_login_window_only_targets_owned_process(monkeypatch):
    import ctypes

    posted = []

    def get_process(handle, owner):
        owner._obj.value = 456 if handle == 22 else 123
        return 1

    def post_message(handle, message, _wparam, _lparam):
        posted.append((handle, message))
        return True

    def enum_windows(callback, parameter):
        callback(11, parameter)
        callback(22, parameter)
        callback(33, parameter)
        return True

    def is_visible(handle):
        return handle != 33

    user32 = SimpleNamespace(GetWindowThreadProcessId=get_process, PostMessageW=post_message,
                             EnumWindows=enum_windows, IsWindowVisible=is_visible)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: user32)
    assert auth._close_owned_browser_windows(123) == 1
    assert posted == [(11, 0x0010)]
