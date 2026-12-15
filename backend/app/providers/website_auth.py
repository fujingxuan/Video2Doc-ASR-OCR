"""Site-scoped login recovery for media and subtitle downloads.

Only application-owned browser profiles are controlled. Existing browser sessions
are read through yt-dlp's supported cookie importer, never by weakening browser
encryption or terminating the user's browser.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from http.cookiejar import Cookie, LoadError, MozillaCookieJar
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.core.config import get_settings
from app.core.errors import PipelineCancelled, PipelineError, PipelineInterrupted
from app.core.secrets import SecretStorageError, protect_secret, reveal_secret
from app.providers.process import ExternalProcessRunner, ProcessResult, process_registry


_LoginResult = TypeVar("_LoginResult")
_TERMINAL_CODES = {"PROCESS_CANCELLED", "PROCESS_TIMEOUT", "PROCESS_UNAVAILABLE", "backend_shutdown"}
_AUTH_MARKERS = (
    "sign in", "log in", "login required", "login_required", "login-required",
    "cookies are no longer valid", "cookies have expired", "use --cookies",
    "cookies are needed", "authentication required", "not authenticated",
    "must be logged in", "registered users", "cookies are required",
    "password-protected", "password protected", "video password",
    "verify you are human", "confirm you're not a bot", "confirm you’re not a bot",
    "captcha", "cloudflare", "please log", "age-restricted", "/login?",
    "请先登录", "需要登录", "请登录", "请先登陆", "未登录", "人机验证", "登录后",
)


def site_host(source: str) -> str:
    parsed = urlsplit(source)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PipelineError("INVALID_INPUT", "网站登录只支持有效的 http 或 https 视频链接")
    if parsed.username or parsed.password:
        raise PipelineError("INVALID_INPUT", "视频链接不能包含用户名或密码")
    try:
        host = parsed.hostname.lower().rstrip(".").encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise PipelineError("INVALID_INPUT", "网站域名无效，请检查视频链接") from exc
    aliases = {
        "youtu.be": "youtube.com", "youtube.com": "youtube.com",
        "b23.tv": "bilibili.com", "bilibili.com": "bilibili.com",
        "xhslink.com": "xiaohongshu.com", "xiaohongshu.com": "xiaohongshu.com",
        "douyin.com": "douyin.com", "tiktok.com": "tiktok.com",
    }
    for alias, canonical in aliases.items():
        if host == alias or host.endswith("." + alias):
            return canonical
    return host.removeprefix("www.")


def is_auth_error(error: PipelineError, *, metadata: bool = False) -> bool:
    if error.code in _TERMINAL_CODES:
        return False
    detail = f"{error.user_message}\n{error.technical_detail or ''}".casefold()
    if any(word in detail for word in (
        "http error 429", "too many requests", "rate limit", "drm protected", "drm-protected",
        "unsupported url", "not available in your country", "geo-restricted",
    )):
        return False
    return (
        error.code == "MEDIA_LOGIN_REQUIRED"
        or any(marker in detail for marker in _AUTH_MARKERS)
        or (metadata and any(marker in detail for marker in ("http error 401", "http error 403", "http error 412")))
    )


def _scoped_cookies(source: str, cookies: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    hosts = {site_host(source), str(urlsplit(source).hostname).lower().encode("idna").decode("ascii")}
    selected = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").lower().lstrip(".").rstrip(".")
        if not domain or "." not in domain:
            continue
        if not any(host == domain or host.endswith("." + domain) for host in hosts):
            continue
        if any(character in str(cookie.get(key) or "")
               for key in ("domain", "name", "value", "path") for character in "\t\r\n\x00"):
            continue
        if not cookie.get("name"):
            continue
        expires = cookie.get("expires", -1)
        try:
            if expires is not None and not math.isfinite(float(expires)):
                continue
            if expires and float(expires) > 0 and float(expires) < time.time():
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        selected.append({key: cookie.get(key) for key in (
            "domain", "name", "value", "path", "expires", "secure", "httpOnly",
        )})
    return tuple(selected)


@dataclass(frozen=True)
class CookieBundle:
    cookies: tuple[dict[str, Any], ...]
    user_agent: str | None = None

    @property
    def fingerprint(self) -> str:
        values = sorted((str(c.get("domain")), str(c.get("path")),
                         str(c.get("name")), str(c.get("value"))) for c in self.cookies)
        return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode()).hexdigest()


@dataclass
class LoginBrowser:
    source: str
    websocket_url: str
    process: asyncio.subprocess.Process | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    manual: bool = False
    profile: Path | None = None
    executable: Path | None = None
    capture_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class WebsiteLoginManager:
    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._cookies: dict[str, CookieBundle] = {}
        self._browsers: dict[str, LoginBrowser] = {}
        self._opening: dict[str, asyncio.Task[LoginBrowser]] = {}

    @property
    def root(self) -> Path:
        return self._root or get_settings().data_dir.parent / "website-login"

    def _path(self, source: str) -> Path:
        key = hashlib.sha256(site_host(source).encode()).hexdigest()
        return self.root / "sessions" / f"{key}.dpapi"

    def cached(self, source: str) -> CookieBundle | None:
        host = site_host(source)
        bundle = self._cookies.get(host)
        if bundle is None:
            try:
                payload = json.loads(reveal_secret(self._path(source).read_text(encoding="utf-8")))
                bundle = CookieBundle(tuple(payload["cookies"]), payload.get("user_agent"))
                self._cookies[host] = bundle
            except (OSError, SecretStorageError, ValueError, KeyError, TypeError):
                return None
        cookies = _scoped_cookies(source, bundle.cookies)
        return CookieBundle(cookies, bundle.user_agent) if cookies else None

    def remember(self, source: str, bundle: CookieBundle) -> None:
        bundle = CookieBundle(_scoped_cookies(source, bundle.cookies), bundle.user_agent)
        if not bundle.cookies:
            return
        self._cookies[site_host(source)] = bundle
        try:
            encrypted = protect_secret(json.dumps(asdict(bundle), ensure_ascii=True))
        except SecretStorageError:
            # Without OS encryption, retain credentials in memory only.
            return
        path = self._path(source)
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(encrypted, encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(path)
        except OSError:
            pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    @contextmanager
    def cookie_file(self, bundle: CookieBundle | None = None) -> Iterator[str]:
        # These files must never enter task workspaces, exports, or logs.
        temporary_root = self.root / "temporary"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="auth-", dir=temporary_root) as folder:
            path = Path(folder) / "cookies.txt"
            jar = MozillaCookieJar(str(path))
            for raw in bundle.cookies if bundle else ():
                expiry = raw.get("expires")
                expires = int(float(expiry)) if expiry and float(expiry) > 0 else None
                domain = str(raw["domain"])
                jar.set_cookie(Cookie(
                    version=0, name=str(raw["name"]), value=str(raw.get("value") or ""),
                    port=None, port_specified=False, domain=domain,
                    domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
                    path=str(raw.get("path") or "/"), path_specified=True,
                    secure=bool(raw.get("secure")), expires=expires, discard=expires is None,
                    comment=None, comment_url=None,
                    rest={"HTTPOnly": ""} if raw.get("httpOnly") else {}, rfc2109=False,
                ))
            jar.save(ignore_discard=True, ignore_expires=True)
            path.chmod(0o600)
            yield str(path)

    def remember_file(self, source: str, path: str, *, user_agent: str | None = None) -> None:
        jar = MozillaCookieJar(path)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, LoadError, ValueError):
            return
        cookies = tuple({
            "name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
            "secure": c.secure, "expires": c.expires, "httpOnly": c.has_nonstandard_attr("HTTPOnly"),
        } for c in jar)
        self.remember(source, CookieBundle(cookies, user_agent))

    def request_cookies(self, source: str, cookie_file: str | None = None) -> MozillaCookieJar | None:
        """Share login with built-in HTTP fallbacks while preserving cookie domains."""
        cookie_file = cookie_file or os.getenv("VIDEO2DOC_YTDLP_COOKIES_FILE")
        jar = MozillaCookieJar(cookie_file) if cookie_file else None
        try:
            if jar is not None:
                jar.load(ignore_discard=True, ignore_expires=True)
                hosts = {site_host(source), str(urlsplit(source).hostname).lower()}
                for cookie in list(jar):
                    domain = cookie.domain.lower().lstrip(".")
                    if not domain or "." not in domain or not any(
                        host == domain or host.endswith("." + domain) for host in hosts
                    ):
                        jar.clear(cookie.domain, cookie.path, cookie.name)
                jar.filename = None
                return jar
            bundle = self.cached(source)
            if bundle:
                with self.cookie_file(bundle) as path:
                    jar = MozillaCookieJar(path)
                    jar.load(ignore_discard=True, ignore_expires=True)
                    jar.filename = None
                    return jar
        except (OSError, LoadError, ValueError):
            return None
        return None

    def browser_candidates(self) -> list[str]:
        if os.name == "nt":
            local = Path(os.getenv("LOCALAPPDATA", ""))
            roaming = Path(os.getenv("APPDATA", ""))
            candidates = [("firefox", roaming / "Mozilla/Firefox/Profiles"),
                          ("edge", local / "Microsoft/Edge/User Data"),
                          ("chrome", local / "Google/Chrome/User Data")]
        else:
            candidates = [("firefox", Path.home() / ".mozilla/firefox"),
                          ("chrome", Path.home() / ".config/google-chrome"),
                          ("chromium", Path.home() / ".config/chromium")]
        return [name for name, path in candidates if path.is_dir()]

    async def open(self, source: str) -> LoginBrowser:
        host = site_host(source)
        existing = self._browsers.get(host)
        if existing and existing.manual and (
            existing.process is None or existing.process.returncode is None
        ):
            return existing
        if existing and host in {"youtube.com", "google.com"}:
            await self.close(source)
            existing = None
        if existing and (existing.process is None or existing.process.returncode is None):
            try:
                if host == "bilibili.com":
                    await self._show_bilibili_login(existing, source)
                else:
                    await self._cdp(existing, "Browser.getVersion")
                return existing
            except (OSError, TimeoutError, PipelineError):
                self._browsers.pop(host, None)
        pending = self._opening.get(host)
        if pending is None:
            pending = asyncio.create_task(self._launch(source))
            self._opening[host] = pending
        try:
            browser = await asyncio.shield(pending)
            self._browsers[host] = browser
            return browser
        finally:
            if pending.done():
                self._opening.pop(host, None)

    async def _launch(self, source: str) -> LoginBrowser:
        host = site_host(source)
        if host in {"youtube.com", "google.com"}:
            return await self._launch_manual(source)
        if host == "bilibili.com":
            browser = await self._launch_debug(source, initial_url="about:blank")
            await self._show_bilibili_login(browser, source)
            return browser
        return await self._launch_debug(source)

    async def _show_bilibili_login(self, browser: LoginBrowser, source: str) -> None:
        # An extension's welcome tab or a restored window can be in front.
        targets = await self._cdp(browser, "Target.getTargets")
        target_id = next((item["targetId"] for item in targets.get("targetInfos", [])
                          if item.get("type") == "page" and item.get("targetId")
                          and item.get("url", "").startswith("https://passport.bilibili.com/")), None)
        if target_id is None:
            url = "https://passport.bilibili.com/login?" + urlencode({"gourl": source})
            target = await self._cdp(browser, "Target.createTarget", {"url": url})
            target_id = target.get("targetId")
        if not target_id:
            raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED", "无法打开 B 站官方登录页，请重新打开登录窗口")
        await self._cdp(browser, "Target.activateTarget", {"targetId": target_id})

    def _profile(self, source: str, *, manual: bool = False) -> Path:
        key = hashlib.sha256(site_host(source).encode()).hexdigest()
        profile = self.root / "browser-profiles" / (key + ("-manual" if manual else ""))
        profile.mkdir(parents=True, exist_ok=True)
        return profile

    @staticmethod
    def _browser_arguments(executable: Path, profile: Path) -> list[str]:
        arguments = [str(executable), f"--user-data-dir={profile}", "--no-first-run",
                     "--no-default-browser-check", "--disable-background-mode"]
        proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or os.getenv("HTTP_PROXY")
        if proxy:
            parsed_proxy = urlsplit(proxy)
            if (parsed_proxy.scheme in {"http", "https", "socks5"} and parsed_proxy.hostname
                    and parsed_proxy.username is None and parsed_proxy.password is None):
                arguments.append(f"--proxy-server={proxy}")
        return arguments

    async def _launch_manual(self, source: str) -> LoginBrowser:
        executable = _browser_executable()
        if executable is None:
            raise PipelineError("MEDIA_LOGIN_BROWSER_UNAVAILABLE", "未找到 Edge 或 Chrome，请配置 Cookie 文件后重试")
        profile = self._profile(source, manual=True)
        # Google account entry takes place in an ordinary browser. Do not
        # attach a debugger or expose automation features during sign-in.
        process = await asyncio.create_subprocess_exec(
            *self._browser_arguments(executable, profile), "--new-window", source,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        return LoginBrowser(source, "", process, manual=True, profile=profile, executable=executable)

    async def _finish_manual(self, browser: LoginBrowser) -> None:
        profile, executable = browser.profile, browser.executable
        if (profile is None or executable is None
                or not profile.resolve().is_relative_to((self.root / "browser-profiles").resolve())):
            raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED", "无法接回专用登录窗口，请重新打开登录窗口")
        # The user explicitly selected Continue. Gracefully close only windows
        # of the process launched for this isolated profile, flushing its DB.
        try:
            if browser.process is not None and browser.process.returncode is None:
                _close_owned_browser_windows(browser.process.pid)
                await asyncio.wait_for(browser.process.wait(), 5)
        except TimeoutError as exc:
            raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED",
                                "请关闭刚才的专用登录窗口，再点击“已完成登录，继续任务”") from exc
        await asyncio.sleep(0.5)
        try:
            attached = await self._launch_debug(browser.source, profile=profile, initial_url="about:blank")
        except PipelineError as exc:
            raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED",
                                "请关闭专用登录窗口后再点继续；已完成的登录会保留") from exc
        browser.websocket_url, browser.process = attached.websocket_url, attached.process
        browser.manual = False

    async def _launch_debug(
        self, source: str, *, profile: Path | None = None, initial_url: str | None = None,
    ) -> LoginBrowser:
        executable = _browser_executable()
        if executable is None:
            raise PipelineError("MEDIA_LOGIN_BROWSER_UNAVAILABLE", "未找到 Edge 或 Chrome，请配置 Cookie 文件后重试")
        profile = profile or self._profile(source)
        active_port = profile / "DevToolsActivePort"
        if active_port.is_file():
            browser = self._browser_from_port_file(source, active_port)
            if browser:
                try:
                    await self._cdp(browser, "Browser.getVersion")
                    return browser
                except (OSError, TimeoutError, PipelineError):
                    pass
            active_port.unlink(missing_ok=True)
        arguments = self._browser_arguments(executable, profile)
        if site_host(source) == "bilibili.com":
            arguments.append("--disable-extensions")
        arguments.extend(["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1"])
        process = await asyncio.create_subprocess_exec(
            *arguments, "--new-window", initial_url or source,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        try:
            for _ in range(75):
                browser = self._browser_from_port_file(source, active_port)
                if browser:
                    try:
                        await self._cdp(browser, "Browser.getVersion")
                    except (OSError, TimeoutError, PipelineError):
                        pass
                    else:
                        # Edge may hand off to another process and exit 0.
                        # The live endpoint is authoritative, not that launcher.
                        browser.process = process if process.returncode is None else None
                        return browser
                if process.returncode not in (None, 0):
                    break
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            await _terminate_browser(process)
            raise
        await _terminate_browser(process)
        raise PipelineError("MEDIA_LOGIN_BROWSER_UNAVAILABLE", "登录窗口启动失败，可在设置中配置 Cookie 文件")

    @staticmethod
    def _browser_from_port_file(source: str, path: Path) -> LoginBrowser | None:
        try:
            port, endpoint, *_ = path.read_text(encoding="utf-8").splitlines()
            if not 0 < int(port) < 65536 or not endpoint.startswith("/devtools/browser/"):
                return None
            if any(character in endpoint for character in "\r\n?#"):
                return None
            return LoginBrowser(source, f"ws://127.0.0.1:{int(port)}{endpoint}")
        except (OSError, ValueError):
            return None

    async def _cdp(self, browser: LoginBrowser, method: str, params: dict | None = None) -> dict[str, Any]:
        try:
            async with connect(browser.websocket_url, open_timeout=4, close_timeout=1,
                               max_size=8 * 1024 * 1024, proxy=None) as socket:
                await socket.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
                async with asyncio.timeout(5):
                    async for message in socket:
                        result = json.loads(message)
                        if result.get("id") == 1:
                            if "error" in result:
                                raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED", "无法读取专用登录窗口状态")
                            return result.get("result", {})
        except (OSError, TimeoutError, ValueError, WebSocketException) as exc:
            raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED", "专用登录窗口连接已关闭") from exc
        raise PipelineError("MEDIA_LOGIN_BROWSER_FAILED", "专用登录窗口没有响应")

    async def capture(self, source: str, *, confirmed: bool = False) -> CookieBundle | None:
        browser = self._browsers.get(site_host(source))
        if browser is None:
            return None
        async with browser.capture_lock:
            if browser.manual:
                if not confirmed:
                    return None
                await self._finish_manual(browser)
            return await self._capture(browser, source)

    async def _capture(self, browser: LoginBrowser, source: str) -> CookieBundle | None:
        try:
            result = await self._cdp(browser, "Storage.getCookies")
            version = await self._cdp(browser, "Browser.getVersion")
        except PipelineError:
            self._browsers.pop(site_host(source), None)
            raise
        agent = str(version.get("userAgent") or "")
        if any(character in agent for character in "\r\n\x00"):
            agent = ""
        cookies = _scoped_cookies(source, result.get("cookies", []))
        return CookieBundle(cookies, agent or None) if cookies else None

    def status(self, source: str) -> dict[str, Any]:
        browser = self._browsers.get(site_host(source))
        waiting = browser is not None and (
            browser.manual or browser.process is None or browser.process.returncode is None
        )
        manual = browser is not None and browser.manual
        saved = self.cached(source) is not None
        if manual:
            message = ("请在常规浏览器窗口完成登录，再点击“已完成登录，继续任务”；"
                       "应用会关闭该专用窗口并接回任务")
        elif waiting:
            message = "请在登录窗口完成登录或验证，完成后任务会自动继续"
        else:
            message = "已有可复用的网站登录状态" if saved else "尚未保存该网站的登录状态"
        return {"site": site_host(source), "state": "waiting" if waiting else (
            "saved" if saved else "idle"), "message": message}

    def signal(self, source: str) -> None:
        browser = self._browsers.get(site_host(source))
        if browser:
            browser.wake.set()

    async def close(self, source: str) -> None:
        browser = self._browsers.pop(site_host(source), None)
        if browser:
            if browser.manual:
                return
            try:
                await self._cdp(browser, "Browser.close")
            except (OSError, TimeoutError, PipelineError):
                pass
            if browser.process is not None:
                try:
                    await asyncio.wait_for(browser.process.wait(), 3)
                except TimeoutError:
                    await _terminate_browser(browser.process)

    async def shutdown(self) -> None:
        for pending in list(self._opening.values()):
            pending.cancel()
        if self._opening:
            await asyncio.gather(*self._opening.values(), return_exceptions=True)
        self._opening.clear()
        await asyncio.gather(*(self.close(browser.source)
                               for browser in list(self._browsers.values())), return_exceptions=True)
        self._cookies.clear()


def _browser_executable() -> Path | None:
    configured = os.getenv("VIDEO2DOC_BROWSER_EXECUTABLE", "").strip()
    candidates = [Path(configured)] if configured else []
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        value = os.getenv(variable)
        if value:
            candidates += [Path(value) / "Microsoft/Edge/Application/msedge.exe",
                           Path(value) / "Google/Chrome/Application/chrome.exe"]
    for name in ("msedge", "chrome", "chromium", "chromium-browser", "google-chrome"):
        discovered = shutil.which(name)
        if discovered:
            candidates.append(Path(discovered))
    return next((path.resolve() for path in candidates if path.is_file()), None)


def _close_owned_browser_windows(process_id: int) -> int:
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    get_process = user32.GetWindowThreadProcessId
    get_process.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    get_process.restype = wintypes.DWORD
    is_visible = user32.IsWindowVisible
    is_visible.argtypes = (wintypes.HWND,)
    is_visible.restype = wintypes.BOOL
    post_message = user32.PostMessageW
    post_message.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    post_message.restype = wintypes.BOOL
    enum_windows = user32.EnumWindows
    enum_windows.argtypes = (callback_type, wintypes.LPARAM)
    enum_windows.restype = wintypes.BOOL
    closed = 0

    def close_window(handle, _parameter):
        nonlocal closed
        owner = wintypes.DWORD()
        get_process(handle, ctypes.byref(owner))
        if owner.value == process_id and is_visible(handle) and post_message(handle, 0x0010, 0, 0):
            closed += 1
        return True

    enum_windows(callback_type(close_window), 0)
    return closed


async def _terminate_browser(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), 3)
    except TimeoutError:
        process.kill()
        await process.wait()
    except ProcessLookupError:
        pass


def _replace_auth(args: Sequence[str], options: list[str]) -> list[str]:
    command = []
    index = 0
    while index < len(args):
        if args[index] in {"--cookies", "--cookies-from-browser", "--user-agent"}:
            index += 2
        else:
            command.append(args[index])
            index += 1
    position = command.index("--") if "--" in command else len(command) - 1
    command[position:position] = options
    return command


async def _ensure_active(cancel_check: Callable) -> None:
    if process_registry.shutting_down:
        raise PipelineInterrupted()
    result = cancel_check()
    cancelled = await result if inspect.isawaitable(result) else result
    if cancelled:
        raise PipelineCancelled()


class AuthenticatedYtDlpRunner:
    def __init__(self, runner: ExternalProcessRunner, source: str, *,
                 enabled: bool, progress: Callable[[float | None, str], None],
                 manager: WebsiteLoginManager | None = None) -> None:
        self.runner = runner
        self.source = source
        self.enabled = enabled
        self.progress = progress
        self.manager = manager or website_login_manager
        self.browser_attempted = False
        self.interactive_attempted = False

    async def _with_bundle(self, args: Sequence[str], bundle: CookieBundle, **kwargs) -> ProcessResult:
        with self.manager.cookie_file(bundle) as path:
            options = ["--cookies", path]
            if bundle.user_agent:
                options.extend(["--user-agent", bundle.user_agent])
            result = await self.runner.run(_replace_auth(args, options), **kwargs)
            # The website may rotate session cookies during extraction or download.
            self.manager.remember_file(self.source, path, user_agent=bundle.user_agent)
            return result

    async def run(self, args: Sequence[str], **kwargs) -> ProcessResult:
        await _ensure_active(kwargs["cancel_check"])
        cached = self.manager.cached(self.source) if "--cookies" not in args else None
        if not self.enabled:
            # Explicitly saved website sessions still work with browser automation disabled.
            if cached:
                return await self._with_bundle(args, cached, **kwargs)
            return await self.runner.run(args, **kwargs)
        metadata = "--dump-single-json" in args or "--skip-download" in args
        try:
            if cached:
                result = await self._with_bundle(args, cached, **kwargs)
                await self.manager.close(self.source)
                return result
            return await self.runner.run(args, **kwargs)
        except PipelineError as initial:
            if not is_auth_error(initial, metadata=metadata):
                raise
            original = initial
        if not self.browser_attempted:
            self.browser_attempted = True
            for browser in self.manager.browser_candidates():
                await _ensure_active(kwargs["cancel_check"])
                self.progress(None, f"{site_host(self.source)} 要求登录，正在尝试复用 {browser} 登录状态")
                with self.manager.cookie_file() as path:
                    command = _replace_auth(args, ["--cookies-from-browser", browser, "--cookies", path])
                    try:
                        result = await self.runner.run(command, **kwargs)
                    except PipelineError as exc:
                        if exc.code in _TERMINAL_CODES:
                            raise
                        continue
                    self.manager.remember_file(self.source, path)
                    self.progress(None, "已复用浏览器登录状态，继续处理")
                    return result
        return await self.retry_after_login(
            original, lambda bundle: self._with_bundle(args, bundle, **kwargs),
            cancel_check=kwargs["cancel_check"], metadata=metadata,
        )

    async def retry_after_login(
        self, original: PipelineError, retry: Callable[[CookieBundle], Awaitable[_LoginResult]],
        *, cancel_check: Callable, metadata: bool = False,
    ) -> _LoginResult:
        """Verify the new session by retrying the operation that actually required login."""
        if not self.enabled or self.interactive_attempted:
            raise original
        self.interactive_attempted = True
        await _ensure_active(cancel_check)
        try:
            browser = await self.manager.open(self.source)
        except (OSError, PipelineError) as exc:
            raise PipelineError(
                "MEDIA_LOGIN_REQUIRED", "无法自动取得网站登录状态。请在任务详情打开登录窗口，"
                "或在应用设置中配置 cookies.txt 后重试。",
                technical_detail=original.technical_detail, log_path=original.log_path,
            ) from exc
        self.progress(None, "已打开登录窗口，请完成登录、扫码或验证码后点击“已完成登录，继续任务”"
                      if browser.manual else "已打开专用登录窗口，请完成登录、扫码或验证码；验证成功后自动继续")
        try:
            wait_seconds = max(30, min(1800, float(os.getenv("VIDEO2DOC_WEBSITE_LOGIN_TIMEOUT", "600"))))
        except ValueError:
            wait_seconds = 600
        deadline = time.monotonic() + wait_seconds
        fingerprint = ""
        last_attempt = 0.0
        while time.monotonic() < deadline:
            await _ensure_active(cancel_check)
            forced = browser.wake.is_set()
            browser.wake.clear()
            try:
                bundle = (await self.manager.capture(self.source, confirmed=True)
                          if browser.manual and forced else await self.manager.capture(self.source))
            except PipelineError:
                bundle = self.manager.cached(self.source)
                if not bundle:
                    break
            if bundle and (forced or (bundle.fingerprint != fingerprint and time.monotonic() - last_attempt >= 15)):
                fingerprint = bundle.fingerprint
                last_attempt = time.monotonic()
                self.progress(None, "正在验证网站登录状态，成功后自动继续原任务")
                try:
                    result = await retry(bundle)
                except PipelineError as exc:
                    if not is_auth_error(exc, metadata=metadata):
                        raise
                else:
                    await self.manager.close(self.source)
                    self.progress(None, "网站登录已验证并保存，继续处理原任务")
                    return result
            try:
                await asyncio.wait_for(browser.wake.wait(), timeout=1)
            except TimeoutError:
                pass
        raise PipelineError(
            "MEDIA_LOGIN_REQUIRED", "网站登录尚未通过验证。请在登录窗口完成登录或验证码，"
            "然后点击“已完成登录，继续任务”；原任务和已完成产物会保留。",
            technical_detail=original.technical_detail, log_path=original.log_path,
        )


website_login_manager = WebsiteLoginManager()
