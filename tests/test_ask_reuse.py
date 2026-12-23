"""`upii ask` reuses a running `upii serve` for the same memory folder.

Discovery file, the checks that decide whether ask may use the server, loopback only,
rendering of every /ask outcome, the fallback, and one end-to-end run against a real
uvicorn server on an ephemeral loopback port compared with the in-process output.
No network beyond 127.0.0.1; the embedding model and the answer model are stubbed.
"""
import hashlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from dataclasses import fields
from unittest.mock import patch

import numpy as np
import pytest
from typer.testing import CliRunner

from upii import cli
from upii.analysis.embeddings import Embedder
from upii.analysis.llm import NOT_FOUND_MESSAGE, LocalLLM, Usage
from upii.core.config import Config, config

INSTANCE = "a" * 32
BASE = "http://127.0.0.1:8799"
# Source paths print with the platform separator (notes\budget.md on Windows), in-process too.
BUDGET = os.path.join("notes", "budget.md")


class FakeModel:
    """8-d hash vectors, unit-normalised (as in test_http_api.py)."""
    DIM = 8

    def _vec(self, text):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        v = np.array([digest[i] / 255.0 for i in range(self.DIM)])
        return list(v / np.linalg.norm(v))

    def encode(self, texts, **_):
        if isinstance(texts, str):
            return np.array(self._vec(texts))
        return np.array([self._vec(t) for t in texts])


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """A memory folder with an (empty) upii.db, so ask's no-memory guard passes."""
    monkeypatch.chdir(tmp_path)
    for var in ("UPII_API_KEY", "UPII_ASK_REUSE", "UPII_LLM_PROVIDER", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(config, "vector_store_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(config, "staging_db_path", str(tmp_path / "staging.db"))
    monkeypatch.setattr(config, "llm_provider", "local")
    monkeypatch.setattr(config, "gemini_api_key", "")
    (tmp_path / "upii.db").write_bytes(b"")
    return tmp_path


def _serve_file(folder, **over):
    info = {"pid": os.getpid(), "port": 8799, "bind": "127.0.0.1", "instance": INSTANCE,
            "version": "test", "config_fingerprint": cli._config_fingerprint(), "started_at": "t"}
    info.update(over)
    cli._write_serve_file(str(folder), info)
    return info


def _health_ok(method, url, body, timeout):
    assert url.startswith(("http://127.0.0.1:", "http://[::1]:"))
    return 200, {"status": "OK", "instance": INSTANCE}


# -- discovery file ----------------------------------------------------------------
def test_serve_file_is_private_and_removed_only_by_its_owner(memory):
    _serve_file(memory)
    path = memory / cli.SERVE_FILE
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    cli._remove_serve_file(str(memory), "b" * 32)   # another instance's: kept
    assert path.exists()
    cli._remove_serve_file(str(memory), INSTANCE)
    assert not path.exists()


def test_fingerprint_tracks_settings_and_environment(memory, monkeypatch):
    fp = cli._config_fingerprint()
    assert fp == cli._config_fingerprint()
    monkeypatch.setenv("OLLAMA_HOST", "http://10.0.0.5:11434")
    assert cli._config_fingerprint() != fp
    monkeypatch.delenv("OLLAMA_HOST")
    monkeypatch.setattr(config, "llm_model", "another-model")
    assert cli._config_fingerprint() != fp


def test_fingerprint_never_contains_the_gemini_key(memory, monkeypatch):
    monkeypatch.setattr(config, "gemini_api_key", "secret-key-value")
    a = cli._config_fingerprint()
    monkeypatch.setattr(config, "gemini_api_key", "other-secret")
    assert cli._config_fingerprint() == a  # only "a key is set" counts


posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes, symlinks and signals")


@posix_only
@pytest.mark.parametrize("plant", ["stale_tmp", "symlink_tmp", "stale_final"])
def test_serve_file_is_0600_whatever_was_planted(memory, tmp_path_factory, plant):
    """A file or symlink at the old predictable tmp name, or an existing 0644 discovery
    file, must not change where the file is written or its mode."""
    victim = tmp_path_factory.mktemp("elsewhere") / "victim"
    victim.write_text("keep")
    old_tmp = memory / f"{cli.SERVE_FILE}.{os.getpid()}.tmp"
    if plant == "stale_tmp":
        old_tmp.write_text("stale")
        old_tmp.chmod(0o644)
    elif plant == "symlink_tmp":
        old_tmp.symlink_to(victim)
    else:
        (memory / cli.SERVE_FILE).write_text("{}")
        (memory / cli.SERVE_FILE).chmod(0o644)
    before = sorted(p.name for p in memory.iterdir())
    old_umask = os.umask(0)
    try:
        _serve_file(memory)
    finally:
        os.umask(old_umask)
    path = memory / cli.SERVE_FILE
    assert not path.is_symlink()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["instance"] == INSTANCE
    assert victim.read_text() == "keep"
    assert sorted(p.name for p in memory.iterdir()) == sorted(set(before) | {cli.SERVE_FILE})


def test_serve_file_tmp_is_removed_when_writing_fails(memory, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", boom)
    with pytest.raises(OSError):
        _serve_file(memory)
    assert [p.name for p in memory.iterdir() if p.name.startswith(cli.SERVE_FILE)] == []


# -- when ask may use the server ------------------------------------------------------
def test_found_when_every_check_passes(memory, monkeypatch):
    _serve_file(memory)
    monkeypatch.setattr(cli, "_http_json", _health_ok)
    assert cli._find_running_server() == BASE


@pytest.mark.parametrize("case", ["no_file", "opt_out", "bad_json", "dead_pid", "other_settings",
                                  "other_instance", "health_error", "health_unreachable", "health_401"])
def test_not_used(memory, monkeypatch, case):
    calls = []

    def http(method, url, body, timeout):
        calls.append(url)
        if case == "other_instance":
            return 200, {"instance": "b" * 32}
        if case == "health_error":
            return 500, {"error": "internal"}
        if case == "health_401":
            return 401, {"error": "unauthorized"}
        if case == "health_unreachable":
            raise ConnectionRefusedError("refused")
        return _health_ok(method, url, body, timeout)

    monkeypatch.setattr(cli, "_http_json", http)
    if case != "no_file":
        _serve_file(memory)
    if case == "opt_out":
        monkeypatch.setenv("UPII_ASK_REUSE", "0")
    if case == "bad_json":
        (memory / cli.SERVE_FILE).write_text("{not json")
    if case == "dead_pid":
        _serve_file(memory, pid=2 ** 22 + 12345)
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid == os.getpid())
    if case == "other_settings":
        _serve_file(memory, config_fingerprint="0" * 64)
    assert cli._find_running_server() is None
    if case in ("no_file", "opt_out", "bad_json", "dead_pid", "other_settings"):
        assert calls == []  # rejected before any connection


@pytest.mark.parametrize("bind,base", [("127.0.0.1", "http://127.0.0.1:9"), ("0.0.0.0", "http://127.0.0.1:9"),
                                       ("192.168.1.20", "http://127.0.0.1:9"), ("myhost.lan", "http://127.0.0.1:9"),
                                       ("::1", "http://[::1]:9"), ("[::1]", "http://[::1]:9")])
def test_only_loopback_is_ever_contacted(bind, base):
    assert cli._loopback_base(bind, 9) == base


def test_api_key_is_sent_when_set(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout):
        seen.update(dict(req.header_items()))
        return Resp()

    monkeypatch.setenv("UPII_API_KEY", "k123")
    with patch("urllib.request.urlopen", urlopen):
        cli._http_json("GET", BASE + "/health", None, 0.5)
    assert seen.get("X-api-key") == "k123"


# -- rendering through the server --------------------------------------------------------
def _src(rank, path, passage):
    return {"rank": rank, "document_path": path, "document_hash": "h", "chunk_hash": "c", "passage": passage}


MODEL = {"name": "stub", "provider": "ollama", "location": "local"}
USAGE = {"input_tokens": 120, "output_tokens": 12, "latency_ms": 1500, "model": "stub", "estimated": False}


def _run_via_server(memory, monkeypatch, replies, args=()):
    """ask with a server that answers /ask with ``replies`` in order; returns (output, bodies)."""
    bodies = []
    queue = list(replies)
    monkeypatch.setattr(cli, "_find_running_server", lambda: BASE)

    def http(method, url, body, timeout):
        assert method == "POST" and url == BASE + "/ask"
        bodies.append(body)
        return queue.pop(0)

    monkeypatch.setattr(cli, "_http_json", http)
    with patch("upii.analysis.search.SearchEngine") as engine:
        r = CliRunner().invoke(cli.app, ["ask", "How much for offsites?", *args])
        assert not engine.called  # the ML stack is not used
    assert r.exit_code == 0, r.output
    return " ".join(r.stdout.split()), bodies


def test_cited_answer(memory, monkeypatch):
    path = str(memory / "notes" / "budget.md")
    out, bodies = _run_via_server(memory, monkeypatch, [(200, {
        "answer": "$20k is budgeted [1].", "found": True, "model": MODEL, "usage": USAGE,
        "sources": [_src(1, path, "We are allocating $20k for team offsites.")]})])
    assert bodies == [{"question": "How much for offsites?", "no_answer": False, "local_only": False}]
    assert cli.REUSE_LINE in out and "port 8799" in out
    assert "Answer: $20k is budgeted [1]." in out
    assert "Answered by: stub (ollama, local)" in out
    assert "Tokens: 120 in, 12 out · 1.5 s" in out
    assert f"Sources used: [1] {BUDGET} We are allocating $20k" in out


def test_uncited_answer_shows_closest_passage(memory, monkeypatch):
    path = str(memory / "notes" / "budget.md")
    out, bodies = _run_via_server(memory, monkeypatch, [
        (200, {"answer": "$20k is budgeted.", "found": True, "model": MODEL, "usage": USAGE, "sources": []}),
        (200, {"answer": None, "found": True, "model": None, "usage": None,
               "sources": [_src(1, path, "Top passage."), _src(2, path, "Second.")]})])
    assert bodies[1] == {"question": "How much for offsites?", "no_answer": True, "local_only": False}
    assert f"{cli.UNCITED_LABEL}: {BUDGET} Top passage." in out
    assert "Second." not in out and "Sources used" not in out


def test_threshold_miss(memory, monkeypatch):
    out, _ = _run_via_server(memory, monkeypatch, [(200, {
        "answer": NOT_FOUND_MESSAGE, "found": False, "model": None, "sources": [], "usage": None,
        "detail": "No passage reached rag_min_similarity 0.2; no model was called."})])
    assert ("Not found in your memory (no passage reached rag_min_similarity 0.20; no model was called)"
            in out)
    assert "Answer:" not in out


def test_model_abstention(memory, monkeypatch):
    out, bodies = _run_via_server(memory, monkeypatch, [(200, {
        "answer": NOT_FOUND_MESSAGE, "found": False, "model": MODEL, "sources": [], "usage": USAGE})])
    assert f"Answer: {NOT_FOUND_MESSAGE}" in out
    assert "Sources used" not in out and cli.UNCITED_LABEL not in out
    assert len(bodies) == 1


def test_no_answer_lists_retrieved_context(memory, monkeypatch):
    path = str(memory / "notes" / "budget.md")
    out, bodies = _run_via_server(memory, monkeypatch, [(200, {
        "answer": None, "found": True, "model": None, "usage": None,
        "sources": [_src(1, path, "First."), _src(2, path, "Second.")]})], ["--no-answer"])
    assert bodies[0]["no_answer"] is True
    assert f"Retrieved context (generation skipped): [1] {BUDGET} First. [2] {BUDGET} Second." in out


def test_generation_failed_prints_the_whole_detail_with_its_ref(memory, monkeypatch):
    # The server sends a fixed message plus "(ref: <8 hex>)" (T-100); all of it is shown,
    # so the ref can be matched with the server's log.
    out, _ = _run_via_server(memory, monkeypatch, [(500, {
        "error": "generation_failed", "detail": "Answer generation failed. (ref: 0123abcd)"})])
    assert "Generation failed: Answer generation failed. (ref: 0123abcd)" in out


@pytest.mark.parametrize("pid", [0, -1])
def test_non_positive_pid_is_never_alive(pid):
    assert cli._pid_alive(pid) is False  # 0 and -1 address process groups


@posix_only
@pytest.mark.parametrize("pid", [10 ** 30, -(10 ** 30), 2 ** 63])
def test_tampered_huge_pid_falls_back_to_in_process(memory, monkeypatch, pid):
    assert cli._pid_alive(pid) is False  # OverflowError from os.kill is "not alive"
    _serve_file(memory, pid=pid)
    monkeypatch.setattr(cli, "_http_json", lambda *a: pytest.fail("must not connect"))
    assert cli._find_running_server() is None
    with patch("upii.analysis.search.SearchEngine") as engine:
        engine.return_value.search.return_value = []
        r = CliRunner().invoke(cli.app, ["ask", "How much for offsites?"])
    assert r.exit_code == 0 and r.exception is None, r.output
    out = " ".join(r.stdout.split())
    assert engine.called and "Not found in your memory" in out
    assert cli.REUSE_LINE not in out and cli.REUSE_FAILED_LINE not in out


def test_server_failure_falls_back_to_in_process(memory, monkeypatch):
    monkeypatch.setattr(cli, "_find_running_server", lambda: BASE)

    def http(method, url, body, timeout):
        raise ConnectionResetError("gone")

    monkeypatch.setattr(cli, "_http_json", http)
    with patch("upii.analysis.search.SearchEngine") as engine:
        engine.return_value.search.return_value = []
        r = CliRunner().invoke(cli.app, ["ask", "How much for offsites?"])
    out = " ".join(r.stdout.split())
    assert cli.REUSE_FAILED_LINE in out
    assert engine.called and "Not found in your memory" in out


@pytest.mark.parametrize("args", [["--debug"], ["--w-relational", "0.5"], ["--w-semantic", "1"]])
def test_debug_and_weights_never_use_the_server(memory, monkeypatch, args):
    monkeypatch.setattr(cli, "_find_running_server", lambda: pytest.fail("must not look for a server"))
    with patch("upii.analysis.search.SearchEngine") as engine:
        engine.return_value.search.return_value = []
        r = CliRunner().invoke(cli.app, ["ask", "q", *args])
    assert r.exit_code == 0 and engine.called
    assert cli.REUSE_LINE not in r.stdout


def test_no_memory_guard_runs_first(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "db_path", str(tmp_path / "upii.db"))
    monkeypatch.setattr(cli, "_find_running_server", lambda: pytest.fail("must not look for a server"))
    r = CliRunner().invoke(cli.app, ["ask", "q"])
    assert "No UPII memory found in this folder." in r.stdout


# -- /health carries the instance ------------------------------------------------------
def test_health_returns_instance(memory, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from upii.analysis.diagnostics import Doctor
    from upii.api.server import create_app

    monkeypatch.setattr(Doctor, "check_model", lambda self: "OK (stubbed)")
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    body = TestClient(create_app(instance=INSTANCE), base_url="http://127.0.0.1").get("/health").json()
    assert body["instance"] == INSTANCE
    assert {"status", "version", "checks", "answer_model"} <= set(body)


# -- end to end: real server on loopback vs in-process -----------------------------------
NOTES = {"budget.md": "# Budget\n\nWe are allocating $20k for team offsites this year.\n",
         "hiring.md": "# Hiring\n\nHiring is paused until Q2 for non-engineering roles.\n"}


def test_end_to_end_same_output_as_in_process(memory, monkeypatch):
    pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")
    from fastapi.testclient import TestClient

    from upii.analysis.diagnostics import Doctor
    from upii.api.server import create_app

    (memory / "upii.db").unlink()
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    monkeypatch.setattr(Doctor, "check_model", lambda self: "OK (stubbed)")
    monkeypatch.setattr(config, "rag_min_similarity", 0.0)  # hash vectors: keep every passage
    monkeypatch.setattr("upii.analysis.llm.ollama.list", lambda: {"models": []})
    monkeypatch.setattr(LocalLLM, "_generate_with_usage",
                        lambda self, prompt: ("$20k for offsites [1].", Usage(100, 8, 900, "stub", False)))
    notes = memory / "notes"
    notes.mkdir()
    for name, text in NOTES.items():
        (notes / name).write_bytes(text.encode("utf-8"))

    app_ = create_app(instance=INSTANCE)
    assert TestClient(app_, base_url="http://127.0.0.1").post(
        "/ingest", json={"path": str(notes), "recursive": True}).status_code == 200

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app_, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        _serve_file(memory, port=port)
        assert cli._find_running_server() == f"http://127.0.0.1:{port}"

        def run(*args, reuse=True):
            if reuse:
                monkeypatch.delenv("UPII_ASK_REUSE", raising=False)
            else:
                monkeypatch.setenv("UPII_ASK_REUSE", "0")
            r = CliRunner().invoke(cli.app, ["ask", "How much for offsites?", *args])
            assert r.exit_code == 0, r.output
            return r.stdout

        outputs = {}
        for args in ((), ("--no-answer",)):
            via, here = run(*args), run(*args, reuse=False)
            assert cli.REUSE_LINE in via and cli.REUSE_LINE not in here
            assert cli.REUSE_FAILED_LINE not in via  # answered by the server, no fallback
            assert [l for l in via.splitlines() if cli.REUSE_LINE not in l] == here.splitlines()
            outputs[args] = here
        answered = " ".join(outputs[()].split())
        assert "Answer: $20k for offsites [1]." in answered
        assert f"Sources used: [1] {os.path.join('notes', '')}" in answered
        assert "Retrieved context (generation skipped):" in outputs[("--no-answer",)]
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


# -- upii serve removes the discovery file when stopped by a signal -----------------------
SERVE_CHILD = """
import sys
from upii.analysis.embeddings import Embedder
Embedder.get_instance = classmethod(lambda cls: None)  # no model download in tests
from upii import cli
sys.argv = ["upii", "serve", "--port", sys.argv[1], "--data-dir", sys.argv[2]]
cli.app()
"""


@posix_only
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_serve_removes_discovery_file_on_signal(tmp_path, sig):
    """uvicorn re-raises SIGTERM after its graceful shutdown, so `finally` never runs;
    the file must still go. SIGINT keeps working as before."""
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OLLAMA_HOST="http://127.0.0.1:9", HF_HUB_OFFLINE="1")
    for var in ("UPII_API_KEY", "UPII_ASK_REUSE"):
        env.pop(var, None)
    log = open(tmp_path / "serve.log", "wb")
    folder = tmp_path / "memory"
    proc = subprocess.Popen([sys.executable, "-c", SERVE_CHILD, str(port), str(folder)],
                            cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 120
        listening = False
        while time.monotonic() < deadline and proc.poll() is None:
            if (folder / cli.SERVE_FILE).exists():
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                    listening = True
                    break
                except OSError:
                    pass
            time.sleep(0.1)
        assert listening, (tmp_path / "serve.log").read_text(errors="replace")
        assert json.loads((folder / cli.SERVE_FILE).read_text())["pid"] == proc.pid
        proc.send_signal(getattr(signal, sig))
        rc = proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        log.close()
    assert not (folder / cli.SERVE_FILE).exists(), (tmp_path / "serve.log").read_text(errors="replace")
    if sig == "SIGTERM":
        assert rc == -signal.SIGTERM  # still ends the way SIGTERM always did
