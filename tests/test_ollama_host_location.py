"""T-059: model_info() reports 'local' for loopback Ollama, 'remote(<host>)' for non-loopback.

Tests cover unset, localhost, 127.0.0.1, ::1, URL forms and LAN/tailnet addresses.
The /ask contract change is that location can now be "remote(<host>)" instead
of always "local".
"""
from unittest.mock import patch

import pytest

from upii.analysis import llm as llm_module
from upii.analysis.llm import LocalLLM


def _llm(monkeypatch, host):
    """A LocalLLM whose Ollama connection check succeeds, with OLLAMA_HOST = host
    (None means unset). Host detection itself is not patched."""
    if host is None:
        monkeypatch.delenv("OLLAMA_HOST", raising=False)
    else:
        monkeypatch.setenv("OLLAMA_HOST", host)
    with patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        return LocalLLM()


LOCAL_HOSTS = [
    None,
    "localhost",
    "localhost:11434",
    "LOCALHOST",
    "127.0.0.1",
    "127.0.0.1:11434",
    "127.0.0.53",
    "http://127.0.0.1:11434",
    "https://127.0.0.1:11434",
    "http://localhost:11434",
    "::1",
    "[::1]",
    "[::1]:11434",
    "http://[::1]:11434",
    "0.0.0.0",
    "0.0.0.0:11434",
]

REMOTE_HOSTS = [
    "192.168.1.100",
    "192.168.1.100:11434",
    "http://192.168.1.100:11434",
    "10.0.0.1",
    "ollama.local",
    "spark-4d97.tail87a643.ts.net",
    "spark-4d97.tail87a643.ts.net:11434",
    "100.101.102.103:11434",
]


@pytest.mark.parametrize("host", LOCAL_HOSTS)
def test_loopback_host_returns_local(monkeypatch, host):
    assert _llm(monkeypatch, host).model_info()["location"] == "local"


@pytest.mark.parametrize("host", REMOTE_HOSTS)
def test_remote_host_returns_remote(monkeypatch, host):
    info = _llm(monkeypatch, host).model_info()
    assert info["location"].startswith("remote("), info
    assert info["location"].endswith(")"), info
    assert host.split("://")[-1].split(":")[0].strip("[]") in info["location"]
    assert info["provider"] == "ollama"


def test_remote_location_format(monkeypatch):
    assert _llm(monkeypatch, "192.168.1.100:11434").model_info()["location"] == "remote(http://192.168.1.100:11434)"


# -- _is_loopback unit tests ----------------------------------------------------


@pytest.mark.parametrize("host", LOCAL_HOSTS + [""])
def test_is_loopback_true(host):
    assert LocalLLM._is_loopback(host) is True


@pytest.mark.parametrize("host", REMOTE_HOSTS)
def test_is_loopback_false(host):
    assert LocalLLM._is_loopback(host) is False


def test_unspecified_address_follows_constant(monkeypatch):
    """0.0.0.0 is local while _UNSPECIFIED_HOST_IS_LOCAL is True; flipping it makes it remote."""
    assert llm_module._UNSPECIFIED_HOST_IS_LOCAL is True
    assert LocalLLM._is_loopback("0.0.0.0") is True
    monkeypatch.setattr(llm_module, "_UNSPECIFIED_HOST_IS_LOCAL", False)
    assert LocalLLM._is_loopback("0.0.0.0") is False
    assert LocalLLM._is_loopback("127.0.0.1") is True


# -- mock fallback ----------------------------------------------------------------


def test_mock_fallback_reports_provider_mock(monkeypatch):
    """When Ollama is unreachable, the mock fallback reports provider 'mock'."""
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    with patch("upii.analysis.llm.ollama.list", side_effect=ConnectionError("refused")):
        llm = LocalLLM()
    assert llm.is_mock
    assert llm.model_info() == {"name": "mock", "provider": "mock", "location": "local"}


# -- _resolve_ollama_host unit tests --------------------------------------------


def test_resolve_ollama_unset(monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    assert LocalLLM._resolve_ollama_host() == ""


def test_resolve_ollama_set(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "192.168.1.100:11434")
    assert LocalLLM._resolve_ollama_host() == "192.168.1.100:11434"


def test_resolve_ollama_strips(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "  localhost  ")
    assert LocalLLM._resolve_ollama_host() == "localhost"


# -- model_label integration ----------------------------------------------------


def test_model_label_for_remote(monkeypatch):
    label = _llm(monkeypatch, "192.168.1.100").model_label()
    assert "remote(http://192.168.1.100)" in label, f"label={label!r}"


def test_model_label_for_local(monkeypatch):
    label = _llm(monkeypatch, "http://127.0.0.1:11434").model_label()
    assert label.endswith("(ollama, local)"), f"label={label!r}"
