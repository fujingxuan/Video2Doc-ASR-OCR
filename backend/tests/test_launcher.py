from __future__ import annotations

import io
import json
import threading
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.response import addinfourl
from uuid import uuid4

import pytest
import video2doc_launcher as launcher


def test_requested_port_is_explicit_for_cli_or_environment() -> None:
    assert launcher._requested_port_is_explicit(["--port", "9000"], {})
    assert launcher._requested_port_is_explicit(["--port=9000"], {})
    assert launcher._requested_port_is_explicit([], {"VIDEO2DOC_PORT": "9000"})
    assert not launcher._requested_port_is_explicit([], {})


def test_fallback_uses_first_available_port(monkeypatch) -> None:
    monkeypatch.setattr(
        launcher,
        "_port_available",
        lambda port: port == launcher.DEFAULT_PORT + 2,
    )
    monkeypatch.setattr(launcher, "_is_video2doc", lambda _url: False)

    assert launcher._find_fallback_port(launcher.DEFAULT_PORT + 1) == (
        "available",
        launcher.DEFAULT_PORT + 2,
    )


def test_fallback_reuses_existing_video2doc_before_starting_another(
    monkeypatch,
) -> None:
    monkeypatch.setattr(launcher, "_port_available", lambda _port: False)
    monkeypatch.setattr(
        launcher,
        "_is_video2doc",
        lambda url: url.endswith(f":{launcher.DEFAULT_PORT + 1}/api/v1/health"),
    )

    assert launcher._find_fallback_port(launcher.DEFAULT_PORT + 1) == (
        "video2doc",
        launcher.DEFAULT_PORT + 1,
    )


def test_fallback_stops_at_port_range_end(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "_port_available", lambda _port: False)
    monkeypatch.setattr(launcher, "_is_video2doc", lambda _url: False)

    assert launcher._find_fallback_port(65535, attempts=100) is None


def test_local_service_discovery_bypasses_configured_proxy(monkeypatch) -> None:
    hosts: list[str] = []
    monkeypatch.setenv("http_proxy", "http://unreachable-proxy.invalid:10808")
    monkeypatch.setattr(launcher.urllib.request, "proxy_bypass", lambda _host: False)

    def respond(_handler, request):
        hosts.append(request.host)
        response = addinfourl(
            io.BytesIO(b'{"service":"video2doc-backend"}'),
            Message(),
            request.full_url,
            code=200,
        )
        response.msg = "OK"
        return response

    monkeypatch.setattr(launcher.urllib.request.HTTPHandler, "http_open", respond)

    assert launcher._is_video2doc("http://127.0.0.1:8765/api/v1/health")
    assert hosts == ["127.0.0.1:8765"]


@pytest.mark.parametrize("payload", [[], None, "unrelated service", {"service": "other"}])
def test_local_service_discovery_rejects_unrelated_payloads(monkeypatch, payload) -> None:
    response = io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(
        launcher.urllib.request,
        "build_opener",
        lambda *_args: SimpleNamespace(open=lambda *_args, **_kwargs: response),
    )

    assert not launcher._is_video2doc("http://127.0.0.1:8765/api/v1/health")


def test_embedded_server_readiness_does_not_require_loopback_http(monkeypatch) -> None:
    monkeypatch.setattr(
        launcher,
        "_is_video2doc",
        lambda _url: pytest.fail("a ready embedded server must not require HTTP self-probes"),
    )

    assert launcher._wait_until_ready(
        SimpleNamespace(started=True),
        SimpleNamespace(is_alive=lambda: True),
    )


def test_embedded_server_readiness_waits_for_successful_startup(monkeypatch) -> None:
    server = SimpleNamespace(started=False)
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: setattr(server, "started", True))

    assert launcher._wait_until_ready(server, SimpleNamespace(is_alive=lambda: True))


@pytest.mark.parametrize("started", [False, True])
def test_embedded_server_readiness_rejects_exited_thread(started: bool) -> None:
    assert not launcher._wait_until_ready(
        SimpleNamespace(started=started),
        SimpleNamespace(is_alive=lambda: False),
    )


def test_embedded_server_readiness_obeys_wall_clock_deadline(monkeypatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(launcher.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(
        launcher.time,
        "sleep",
        lambda seconds: setattr(clock, "now", clock.now + seconds),
    )

    assert not launcher._wait_until_ready(
        SimpleNamespace(started=False),
        SimpleNamespace(is_alive=lambda: True),
        timeout_seconds=0.12,
    )
    assert clock.now == pytest.approx(0.12)


@pytest.mark.skipif(launcher.os.name != "nt", reason="Windows standalone launch")
def test_standalone_launch_opens_window_when_http_probe_is_unavailable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import alembic.command
    import uvicorn
    from app.main import app

    opened: list[str] = []

    class EmbeddedServer:
        def __init__(self, _config):
            self.started = False
            self.should_exit = False

        def run(self):
            self.started = True
            while not self.should_exit:
                threading.Event().wait(0.005)

    monkeypatch.setattr(
        launcher.sys, "argv", ["Video2Doc.exe", "--app-home", str(tmp_path)]
    )
    monkeypatch.setattr(launcher.os, "environ", dict(launcher.os.environ))
    monkeypatch.setattr(launcher, "_INSTANCE_MUTEX_HANDLE", None)
    monkeypatch.setattr(launcher, "_try_acquire_instance_mutex", lambda: -1)
    monkeypatch.setattr(launcher, "_port_available", lambda _port: True)
    monkeypatch.setattr(
        launcher, "_is_video2doc", lambda _url: pytest.fail("loopback HTTP is unavailable")
    )
    monkeypatch.setattr(alembic.command, "upgrade", lambda *_args: None)
    monkeypatch.setattr(uvicorn, "Server", EmbeddedServer)
    monkeypatch.setattr(launcher, "_find_application_windows", lambda: ())
    monkeypatch.setattr(
        launcher,
        "_open_standalone_window",
        lambda url, _root: opened.append(url) or SimpleNamespace(poll=lambda: 0),
    )
    monkeypatch.setattr(launcher, "_wait_for_application_window", lambda _excluded: 42)
    monkeypatch.setattr(launcher, "_standalone_window_running", lambda *_args: False)
    monkeypatch.setattr(app.state, "request_shutdown", None, raising=False)

    assert launcher.main() == 0
    assert opened == [f"http://127.0.0.1:{launcher.DEFAULT_PORT}/"]


def test_edge_executable_prefers_explicit_configuration(tmp_path: Path) -> None:
    executable = tmp_path / "msedge.exe"
    executable.write_bytes(b"edge")

    assert launcher._edge_executable(
        {"VIDEO2DOC_BROWSER_EXECUTABLE": str(executable)}
    ) == executable.resolve()


def test_standalone_edge_profile_disables_extension_onboarding(tmp_path: Path) -> None:
    executable = tmp_path / "msedge.exe"
    profile = tmp_path / "profile"
    arguments = launcher._standalone_window_arguments(
        executable,
        "http://127.0.0.1:8765/",
        profile,
    )

    assert "--disable-extensions" in arguments
    assert "--disable-component-extensions-with-background-pages" in arguments
    assert f"--user-data-dir={profile}" in arguments


def test_windowless_launcher_supplies_streams_for_uvicorn(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from uvicorn.logging import DefaultFormatter

    monkeypatch.setattr(launcher.sys, "stdout", None)
    monkeypatch.setattr(launcher.sys, "stderr", None)

    stream = launcher._ensure_output_streams(tmp_path / "launcher.log")
    try:
        DefaultFormatter("%(message)s")
        print("windowless-output")
        assert launcher.sys.stdout is stream
        assert launcher.sys.stderr is stream
    finally:
        stream.close()

    assert "windowless-output" in (tmp_path / "launcher.log").read_text(
        encoding="utf-8"
    )


def test_windows_instance_mutex_blocks_duplicate_process() -> None:
    if launcher.os.name != "nt":
        pytest.skip("Windows named mutex is only available on Windows")

    name = rf"Local\Video2Doc.Test.{uuid4().hex}"
    first_handle = launcher._try_acquire_instance_mutex(name)
    assert first_handle is not None
    try:
        assert launcher._try_acquire_instance_mutex(name) is None
    finally:
        launcher._close_instance_mutex(first_handle)


def test_duplicate_launch_exits_before_opening_another_window(
    tmp_path: Path,
    monkeypatch,
) -> None:
    activated: list[bool] = []
    monkeypatch.setattr(
        launcher.sys,
        "argv",
        ["Video2Doc.exe", "--app-home", str(tmp_path)],
    )
    monkeypatch.setattr(launcher, "_try_acquire_instance_mutex", lambda: None)
    monkeypatch.setattr(
        launcher,
        "_open_standalone_window",
        lambda *_args: pytest.fail("duplicate launch must not open a window"),
    )
    monkeypatch.setattr(
        launcher,
        "_activate_existing_window",
        lambda: activated.append(True) or True,
    )

    assert launcher.main() == 0
    assert activated == [True]


def test_standalone_window_tracks_real_window_handle(monkeypatch) -> None:
    process = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(launcher, "_is_window_open", lambda handle: handle == 100)

    assert launcher._standalone_window_running(process, 100)
    assert not launcher._standalone_window_running(process, 200)
    assert launcher._standalone_window_running(process, None)


def test_application_window_wait_ignores_preexisting_edge_windows(monkeypatch) -> None:
    observed = iter([(11,), (11, 22)])
    monkeypatch.setattr(launcher.os, "name", "nt")
    monkeypatch.setattr(
        launcher,
        "_find_application_windows",
        lambda: next(observed),
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)

    assert launcher._wait_for_application_window({11}, attempts=2) == 22
