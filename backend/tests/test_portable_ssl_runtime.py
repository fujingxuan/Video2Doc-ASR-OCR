from __future__ import annotations

import shutil
import ssl
from pathlib import Path

import certifi
import httpx
import pytest

from app.core.errors import PipelineError
from app.providers import managed_runtime


def test_relocated_ssl_module_requires_its_certificate_policy_resource(monkeypatch, tmp_path):
    policy = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
    if not policy.is_file():
        pytest.skip("This Python runtime does not require an adjacent policy resource")
    monkeypatch.setattr(ssl, "__file__", str(tmp_path / "ssl.py"))
    with pytest.raises(FileNotFoundError):
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    shutil.copy2(policy, tmp_path / policy.name)
    context = ssl.create_default_context(cafile=certifi.where())
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert context.get_ca_certs()
    with httpx.Client(trust_env=False):
        pass


def test_gateway_network_resource_error_is_not_reported_as_workspace_error(monkeypatch):
    def missing_resource(**_kwargs):
        raise FileNotFoundError("missing SSL policy resource")

    monkeypatch.setattr(managed_runtime.httpx, "AsyncClient", missing_resource)
    coroutine = managed_runtime._healthy("http://127.0.0.1:8101")
    try:
        with pytest.raises(PipelineError) as error:
            coroutine.send(None)
        assert error.value.code == "GATEWAY_RUNTIME_NETWORK_FAILED"
    finally:
        coroutine.close()
