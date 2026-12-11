"""T-059: model_info() reports 'local' for loopback Ollama, 'remote(<host>)' for non-loopback.

Tests cover unset, localhost, 127.0.0.1, ::1 and a LAN address.
The /ask contract change is that location can now be "remote(<host>)" instead
of always "local".
"""
import os
from unittest.mock import patch

import pytest

from upii.analysis.llm import LocalLLM
from upii.core.config import config


def test_unset_host_returns_local(monkeypatch):
    """Unset OLLAMA_HOST → defaults to localhost → local."""
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_localhost_returns_local(monkeypatch):
    """OLLAMA_HOST=localhost → local."""
    monkeypatch.setenv("OLLAMA_HOST", "localhost")
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_127_dot_0_dot_0_dot_1_returns_local(monkeypatch):
    """OLLAMA_HOST=127.0.0.1 → local (loopback)."""
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1")
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_loopback_with_port_returns_local(monkeypatch):
    """OLLAMA_HOST=127.0.0.1:11435 → local (loopback)."""
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11435")
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_ipv6_loopback_returns_local(monkeypatch):
    """OLLAMA_HOST=[::1]:11434 → local (loopback)."""
    monkeypatch.setenv("OLLAMA_HOST", "[::1]:11434")
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_0_dot_0_dot_0_dot_0_returns_local(monkeypatch):
    """OLLAMA_HOST=0.0.0.0 → local (unspecified)."""
    monkeypatch.setenv("OLLAMA_HOST", "0.0.0.0")
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    assert llm.model_info()["location"] == "local"


def test_lan_host_returns_remote(monkeypatch):
    """OLLAMA_HOST=192.168.1.100:11434 → remote."""
    monkeypatch.setenv("OLLAMA_HOST", "192.168.1.100:11434")
    with patch.object(LocalLLM, "_is_loopback", return_value=False), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    info = llm.model_info()
    assert info["location"].startswith("remote(")


def test_hostname_returns_remote(monkeypatch):
    """OLLAMA_HOST=ollama.local → remote (non-IP)."""
    monkeypatch.setenv("OLLAMA_HOST", "ollama.local")
    with patch.object(LocalLLM, "_is_loopback", return_value=False), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    info = llm.model_info()
    assert info["location"].startswith("remote(")
    assert "ollama.local" in info["location"]


# -- _is_loopback unit tests ----------------------------------------------------


@pytest.mark.parametrize("host, expected", [
    ("", True),
    ("localhost", True),
    ("LOCALHOST", True),
    ("127.0.0.1", True),
    ("127.0.0.53", True),
    ("127.0.0.1:11435", True),
    ("[::1]", True),
    ("[::1]:11434", True),
    ("0.0.0.0", True),
    ("0.0.0.0:11434", True),
    ("192.168.1.100", False),
    ("10.0.0.1", False),
    ("ollama.local", False),
])
def test_is_loopback(host, expected):
    assert LocalLLM._is_loopback(host) == expected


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
    """model_label shows remote location."""
    monkeypatch.setenv("OLLAMA_HOST", "192.168.1.100")
    with patch.object(LocalLLM, "_is_loopback", return_value=False), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    label = llm.model_label()
    assert "remote" in label, f"label={label!r}"


def test_model_label_for_local():
    """model_label shows local for loopback."""
    with patch.object(LocalLLM, "_is_loopback", return_value=True), \
         patch("upii.analysis.llm.ollama.list", return_value={"models": []}):
        llm = LocalLLM()
    label = llm.model_label()
    assert "local" in label
