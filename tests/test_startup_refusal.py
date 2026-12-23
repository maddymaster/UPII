"""T-101: the HTTP API refuses to start where the network can reach it without a key.

`upii serve` exits 1, before binding and before writing its discovery file, when the bind
address is not loopback or UPII_ALLOWED_HOSTS names a non-loopback host, and
UPII_API_KEY is not set. A remote client can send `Host: localhost`, so the Host check
alone does not protect a server bound to another interface.

create_app() refuses too (it raises) when its allowed hosts are not all loopback and
there is no key, for anyone who embeds the app in their own server.
"""
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
from typer.testing import CliRunner  # noqa: E402

from upii.analysis.embeddings import Embedder  # noqa: E402
from upii.cli import SERVE_FILE, app  # noqa: E402

from test_http_api import FakeModel  # noqa: E402


@pytest.fixture
def folder(tmp_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    monkeypatch.chdir(tmp_path)
    for var in ("UPII_API_KEY", "UPII_ALLOWED_HOSTS", "UPII_ALLOWED_ORIGINS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    run = MagicMock()
    monkeypatch.setattr("uvicorn.run", run)
    return mem, run


def serve(mem, *args):
    return CliRunner().invoke(app, ["serve", "--data-dir", str(mem), "--port", "18765", *args])


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "lan.example"])
def test_non_loopback_bind_without_key_refuses(folder, host):
    mem, run = folder
    result = serve(mem, "--host", host)
    assert result.exit_code == 1, result.output
    assert "UPII_API_KEY" in result.output
    run.assert_not_called()
    assert not (mem / SERVE_FILE).exists()


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "lan.example"])
def test_non_loopback_bind_with_key_starts(folder, monkeypatch, host):
    mem, run = folder
    monkeypatch.setenv("UPII_API_KEY", "k")
    result = serve(mem, "--host", host)
    assert result.exit_code == 0, result.output
    run.assert_called_once()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_bind_without_key_starts(folder, host):
    mem, run = folder
    result = serve(mem, "--host", host)
    assert result.exit_code == 0, result.output
    run.assert_called_once()


def test_allowed_hosts_naming_another_machine_without_key_refuses(folder, monkeypatch):
    # Bound to loopback behind a reverse proxy, but other host names let through.
    mem, run = folder
    monkeypatch.setenv("UPII_ALLOWED_HOSTS", "memory.lan.example")
    result = serve(mem, "--host", "127.0.0.1")
    assert result.exit_code == 1, result.output
    assert "UPII_ALLOWED_HOSTS" in result.output
    run.assert_not_called()
    assert not (mem / SERVE_FILE).exists()


def test_allowed_hosts_loopback_only_without_key_starts(folder, monkeypatch):
    mem, run = folder
    monkeypatch.setenv("UPII_ALLOWED_HOSTS", "localhost,127.0.0.1")
    assert serve(mem).exit_code == 0
    run.assert_called_once()


# -- create_app ---------------------------------------------------------------------
def test_create_app_refuses_non_loopback_hosts_without_key(folder, monkeypatch):
    from upii.api.server import create_app
    with pytest.raises(Exception, match="UPII_API_KEY"):
        create_app(allowed_hosts=["lan.example"])
    monkeypatch.setenv("UPII_ALLOWED_HOSTS", "lan.example")
    with pytest.raises(Exception, match="UPII_API_KEY"):
        create_app()


def test_create_app_with_key_or_loopback_builds(folder, monkeypatch):
    from upii.api.server import create_app
    create_app(allowed_hosts=["127.0.0.1", "localhost"])
    monkeypatch.setenv("UPII_API_KEY", "k")
    create_app(allowed_hosts=["lan.example"])
