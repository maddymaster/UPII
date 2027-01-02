"""Command-line interface for the UPII engine.

Exposes ``upii`` as a Typer app with subcommands for ingestion, search, ask,
health checks, MCP server management, knowledge-graph rendering, and doctor-style
diagnostics. All output is structured (JSON when ``--json``) or human-readable.
"""
from typing import List, Optional
import typer
import uuid
import logging
import os
import sys
from typing import Optional
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from upii.core.config import config
from upii.core.types import Document, RankedChunk

logger = logging.getLogger("upii.cli")

app = typer.Typer()
console = Console()

# Local MCP server subcommands (`upii mcp serve|enable|disable|status`).
from upii.mcp.cli import mcp_app
app.add_typer(mcp_app, name="mcp")


def _source_paths(results) -> dict:
    """doc_hash -> document path as stored at ingest, for display. Read-only: never
    creates a store (an empty folder stays empty); unknown hashes are left out."""
    paths = {}
    if not os.path.exists(config.db_path):
        return paths
    try:
        from upii.storage.db import DB
        db = DB()
        for h in {r.doc_hash for r in results}:
            doc = db.get_document_by_id(h)
            if doc and doc.get("source_path"):
                paths[h] = doc["source_path"]
    except Exception:
        pass
    return paths


def _display_path(path: str) -> str:
    """Relative to the current folder when inside it, else with ~ for the home folder."""
    try:
        rel = os.path.relpath(path)
        if not rel.startswith(".."):
            return rel
    except ValueError:  # another drive on Windows
        pass
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


def _source_label(r, paths: dict) -> str:
    return _display_path(paths[r.doc_hash]) if r.doc_hash in paths else r.doc_hash


UNCITED_LABEL = "Closest passage (not cited by the model)"


def format_usage(usage) -> Optional[str]:
    """``"Tokens: 812 in, 64 out · 2.3 s"`` (plus ``" (estimated)"``); None when no model ran."""
    if usage is None or not hasattr(usage, "input_tokens"):
        return None
    line = f"Tokens: {usage.input_tokens} in, {usage.output_tokens} out · {usage.latency_ms / 1000:.1f} s"
    return line + " (estimated)" if usage.estimated else line


MATCH_NOTE = "This compares words and does not prove a claim."


def format_verification(verification) -> Optional[str]:
    """One line on whether the answer's sentences match their cited sources, or None."""
    if verification is None:
        return None
    if isinstance(verification, dict):
        verified = verification.get("verified")
        sentences = verification.get("sentences") or []
        supported = sum(1 for s in sentences if s.get("supported"))
        stripped = verification.get("stripped_citations") or []
        uncited = verification.get("uncited_count", 0)
    else:
        verified = getattr(verification, "verified", None)
        sentences = getattr(verification, "sentences", None) or []
        supported = sum(1 for s in sentences if getattr(s, "supported", False))
        stripped = getattr(verification, "stripped_citations", None) or []
        uncited = getattr(verification, "uncited_count", 0)
    if verified is None:
        return None
    if not sentences:
        return None if verified else f"Sources not matched (no sentence to check). {MATCH_NOTE}"
    parts = [f"{supported}/{len(sentences)} sentences"]
    if uncited:
        parts.append(f"{uncited} uncited")
    if stripped:
        parts.append(f"stripped invalid citations {stripped}")
    status = "Sources matched" if verified else "Sources not matched"
    return f"{status} (" + "; ".join(parts) + f"). {MATCH_NOTE}"


def display_answer(text) -> str:
    """Answer text as shown to a person: Markdown bold markers removed ("**x**" -> "x").

    Some models bold key facts. The terminal and the overlay show plain text, so the
    asterisks would appear literally. Citations such as [1] are kept; the model's raw
    answer (HTTP /ask, MCP) is not changed.
    """
    return (text or "").replace("**", "")


def _excerpt(text, width: int = 240) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= width else flat[: width - 1].rstrip() + "…"



# -- reuse a running `upii serve` (upii ask) -----------------------------------
# `upii serve` writes SERVE_FILE into the memory folder it serves; `upii ask` in that
# folder sends the question to it over loopback instead of loading the ML stack again.
# Any failed check means ask answers in-process, exactly as without a server.
SERVE_FILE = ".upii_serve.json"
REUSE_ENV = "UPII_ASK_REUSE"          # "0" turns reuse off
HEALTH_TIMEOUT_S = 0.5
ASK_TIMEOUT_S = 900                   # the model may take minutes on a large prompt
REUSE_LINE = "Using the running UPII API"
REUSE_FAILED_LINE = "Running UPII process did not answer; answering here instead."


def _memory_folder() -> str:
    return os.path.dirname(os.path.abspath(config.db_path))


def _config_fingerprint() -> str:
    """SHA-256 over the effective settings: every Config field (store paths absolute),
    the effective OLLAMA_HOST and whether a Gemini key is set (never the key).

    `upii serve` and `upii ask` compute it the same way; equal values mean the server
    answers with the settings ask would use itself."""
    import hashlib
    import json
    from dataclasses import fields

    from upii.core.config import Config

    values = {}
    for f in fields(Config):
        v = getattr(config, f.name)
        if f.name in ("db_path", "vector_store_path", "staging_db_path"):
            v = os.path.abspath(v)
        elif f.name == "gemini_api_key":
            v = bool(v)
        values[f.name] = v
    values["_ollama_host"] = (os.environ.get("OLLAMA_HOST") or "").strip()
    values["_gemini_key_env"] = bool(os.environ.get("GEMINI_API_KEY"))
    blob = json.dumps(values, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _write_serve_file(folder: str, info: dict) -> str:
    """Write the discovery file atomically, readable by this user only.

    The temporary file is new and randomly named (mkstemp: O_CREAT|O_EXCL, O_NOFOLLOW
    where available, mode 0600), so a planted symlink or an existing file cannot
    change where it is written or its mode. It is removed if anything fails."""
    import json
    import tempfile

    path = os.path.join(folder, SERVE_FILE)
    fd, tmp = tempfile.mkstemp(prefix=SERVE_FILE + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(info, fh)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return path


def _remove_serve_file(folder: str, instance: str) -> None:
    """Remove the discovery file only if it is still ours (another serve may have replaced it)."""
    import json

    path = os.path.join(folder, SERVE_FILE)
    try:
        with open(path) as fh:
            if json.load(fh).get("instance") != instance:
                return
        os.remove(path)
    except (OSError, ValueError, AttributeError):
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:  # 0 and negative pids address process groups, never one server
        return False
    if os.name == "nt":  # no cheap check; the instance match on /health covers it
        return True
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OverflowError, ValueError, OSError):  # gone, or not a valid pid (tampered file)
        return False
    return True


def _remove_serve_file_on_sigterm(folder: str, instance: str):
    """Install a SIGTERM handler that removes the discovery file, then lets SIGTERM do
    what it did before. Returns the previous handler (to restore), or None if not installed.

    uvicorn shuts down gracefully on SIGTERM, restores the handler it found and raises
    the signal again, so the process ends before `finally` blocks run. This handler is
    the one it restores. SIGINT is left alone: it ends as KeyboardInterrupt, and the
    `finally` in serve removes the file."""
    import signal

    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is None:
        return None
    try:
        previous = signal.getsignal(sigterm)
    except (ValueError, OSError):
        return None

    def handler(signum, frame):
        _remove_serve_file(folder, instance)
        signal.signal(sigterm, previous if previous is not None else signal.SIG_DFL)
        if callable(previous):
            previous(signum, frame)
        elif previous in (signal.SIG_DFL, None):
            signal.raise_signal(signum)  # default action: end the process with SIGTERM

    try:
        signal.signal(sigterm, handler)
    except (ValueError, OSError):  # not the main thread
        return None
    return previous


def _loopback_base(bind: str, port: int) -> str:
    """Only ever loopback: [::1] for a server bound to ::1, else 127.0.0.1."""
    host = "[::1]" if str(bind).strip("[]") == "::1" else "127.0.0.1"
    return f"http://{host}:{port}"


def _http_json(method: str, url: str, body: Optional[dict], timeout: float):
    """(status, parsed JSON) for a loopback request; raises OSError on connection failure."""
    import json
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    key = os.environ.get("UPII_API_KEY")
    if key:
        headers["X-API-Key"] = key
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8") or "null")
        except ValueError:
            payload = None
        return e.code, payload


def _find_running_server() -> Optional[str]:
    """Base URL of a `upii serve` for this memory folder with these settings, else None."""
    import json

    if os.environ.get(REUSE_ENV, "").strip() == "0":
        return None
    try:
        with open(os.path.join(_memory_folder(), SERVE_FILE)) as fh:
            info = json.load(fh)
        pid, port, instance = int(info["pid"]), int(info["port"]), str(info["instance"])
        bind, fingerprint = str(info.get("bind", "127.0.0.1")), info["config_fingerprint"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (0 < port < 65536) or not instance or not _pid_alive(pid):
        return None
    if fingerprint != _config_fingerprint():
        return None
    base = _loopback_base(bind, port)
    try:
        status, health = _http_json("GET", base + "/health", None, HEALTH_TIMEOUT_S)
    except Exception:
        return None
    if status != 200 or not isinstance(health, dict) or health.get("instance") != instance:
        return None
    return base


class _ServerUnavailable(Exception):
    """The running server could not answer; ask falls back to in-process."""


def _print_no_model(reason: str) -> None:
    """No model replied: say so, and never print anything that could pass for an answer."""
    console.print(f"\n[red]No answer: {escape(reason)}[/red]")
    console.print("[dim]To see the matching passages without a model, add --no-answer.[/dim]")


def _ask_via_server(base: str, question: str, no_answer: bool, min_similarity: Optional[float] = None) -> None:
    """Ask the running server and print exactly what the in-process path prints.

    Raises _ServerUnavailable when it cannot answer (nothing has been printed then)."""
    from types import SimpleNamespace

    def post(body: dict):
        try:
            status, data = _http_json("POST", base + "/ask", body, ASK_TIMEOUT_S)
        except Exception as e:
            raise _ServerUnavailable(str(e))
        if isinstance(data, dict) and (status, data.get("error")) in (
                (500, "generation_failed"), (503, "local_model_unavailable")):
            return status, data
        if status != 200 or not isinstance(data, dict):
            raise _ServerUnavailable(f"HTTP {status}")
        return status, data

    extra = {"min_similarity": min_similarity} if min_similarity is not None else {}
    eff_min_sim = config.rag_min_similarity if min_similarity is None else min_similarity
    if no_answer:
        _, data = post({"question": question, "no_answer": True, "local_only": False, **extra})
        sources = data.get("sources") or []
        if not sources:
            console.print("\n[yellow]No relevant context found.[/yellow]")
            return
        console.print("\n[bold]Retrieved context[/bold] [dim](generation skipped)[/dim]:")
        for i, src in enumerate(sources):
            console.print(f"\n[dim]\\[{i+1}][/dim] [blue]{escape(_api_source_label(src))}[/blue]")
            console.print(f"[italic]{escape(_excerpt(src.get('passage')))}[/italic]")
        return

    with console.status("[bold green]Thinking...[/bold green]"):
        status, data = post({"question": question, "no_answer": False, "local_only": False, **extra})
    if status == 500:
        detail = data.get("detail", "")
        console.print(f"[red]Generation failed: {escape(detail)}[/red]")
        return
    if status == 503:
        _print_no_model("The running server has no answer model. Start Ollama (`ollama serve`) "
                        "and check that the model is installed (`ollama list`).")
        raise typer.Exit(code=1)
    model = data.get("model")
    if not data.get("found") and model is None:
        # No passage reached the threshold: the server called no model.
        console.print(f"\n[yellow]Not found in your memory[/yellow] [dim](no passage reached "
                      f"rag_min_similarity {eff_min_sim:.2f}; no model was called)[/dim]")
        return

    console.print("\n[bold]Answer:[/bold]")
    console.print(display_answer(data.get("answer")))
    m = model or {}
    console.print(f"\n[dim]Answered by: {m.get('name', '?')} ({m.get('provider', '?')}, "
                  f"{m.get('location', '?')})[/dim]")
    usage = data.get("usage")
    usage_line = format_usage(SimpleNamespace(**usage)) if isinstance(usage, dict) else None
    if usage_line:
        console.print(f"[dim]{usage_line}[/dim]")
    if data.get("found"):
        ver_line = format_verification(data.get("verification"))
        if ver_line:
            console.print(f"[dim]{ver_line}[/dim]")

    sources = data.get("sources") or []
    if data.get("found") and sources:
        console.print("\n[dim]Sources used:[/dim]")
        for src in sources:
            console.print(f"\\[{src.get('rank')}] {escape(_api_source_label(src))}")
            console.print(f"    [dim]{escape(_excerpt(src.get('passage')))}[/dim]")
    elif data.get("found"):
        # Answered without citing: show the passage retrieval ranked first, as in-process
        # does. The same retrieval with no_answer gives the same ranking.
        try:
            _, ctx = post({"question": question, "no_answer": True, "local_only": False, **extra})
        except _ServerUnavailable:
            return
        ranked = ctx.get("sources") or []
        if ranked:
            src = ranked[0]
            console.print(f"\n[dim]{UNCITED_LABEL}:[/dim]")
            console.print(f"{escape(_api_source_label(src))}")
            console.print(f"    [dim]{escape(_excerpt(src.get('passage')))}[/dim]")


def _api_source_label(src: dict) -> str:
    path = src.get("document_path")
    return _display_path(path) if path else (src.get("document_hash") or "?")


def _print_fusion_debug(results, weights: Optional[dict]) -> None:
    """Render the per-signal fusion breakdown for `upii ask --debug`.

    Shows, for each retrieved chunk, the fused score and how much each signal
    (semantic / temporal / relational) contributed to it, so it's obvious *why* a
    chunk ranked where it did.
    """
    from upii.analysis.rehydration import SIGNALS

    w = config.fusion_weights()
    if weights:
        w.update({k: v for k, v in weights.items() if v is not None})

    console.print("\n[bold cyan]Fusion Ranking Analysis[/bold cyan]")
    console.print(
        "[dim]weights: " + ", ".join(f"{s}={w[s]:g}" for s in SIGNALS) + "[/dim]"
    )

    # The signal columns carry the point of this view, so pin them no_wrap and let
    # the free-text Chunk column give up width instead (Rich otherwise starves the
    # numeric columns to ellipses to fit a long, no_wrap chunk).
    table = Table(show_lines=False)
    table.add_column("#", style="dim", justify="right", no_wrap=True)
    table.add_column("Fused", style="bold", justify="right", no_wrap=True)
    for s in SIGNALS:
        table.add_column(s.capitalize(), justify="right", no_wrap=True)
    table.add_column("Dominant", style="green", no_wrap=True)
    table.add_column("Chunk", style="italic", overflow="ellipsis", max_width=34)

    for i, r in enumerate(results):
        if not isinstance(r, RankedChunk):
            table.add_row(str(i + 1), "N/A", "-", "-", "-", "-", (r.text or "")[:50])
            continue
        cells = [str(i + 1), f"{r.score:.3f}"]
        for s in SIGNALS:
            sig = r.signals.get(s, 0.0)
            contrib = r.contributions.get(s, 0.0)
            # "signal->contribution": raw normalised score and its weighted share.
            cells.append(f"{sig:.2f}->{contrib:.2f}" if sig else "·")
        cells.append(r.source_signal)
        cells.append(" ".join((r.text or "").split())[:50])
        table.add_row(*cells)

    console.print(table)

@app.callback()
def main(debug: bool = typer.Option(False, "--debug", help="Enable debug logging")):
    """
    UPII: Local-first personal memory substrate.
    """
    from upii.core.logger import setup_logging
    setup_logging(debug)
    if debug:
         logger.info("Debug mode enabled")

@app.command()
def doctor():
    """Run system health checks."""
    from upii.analysis.diagnostics import Doctor, remediation

    console.print("[bold]Running UPII Doctor...[/bold]")
    doc = Doctor()
    report = doc.check_all()

    fail_count = 0

    for check, result in report.items():
        color = "green"
        if result.startswith("FAIL"):
            color = "red"
            fail_count += 1
        elif result.startswith("WARN"):
            color = "yellow"
        elif result.startswith("READY"):
            color = "cyan"

        console.print(f"[{color}]{check.ljust(15)}: {result}[/{color}]")
        hint = remediation(check, result)
        if hint and result.startswith(("WARN", "FAIL")):
            console.print(f"  [dim]-> {hint}[/dim]")

    if fail_count > 0:
        console.print(f"\n[bold red]doctor: FAIL ({fail_count} checks)[/bold red]")
        raise typer.Exit(1)
    else:
        console.print("\n[bold green]doctor: PASS[/bold green]")


@app.command("repair-chunks")
def repair_chunks():
    """Add chunk rows a store written before shared-chunk ownership lost (T-102).

    Reads the vector store, never changes it, and deletes nothing. Back up upii.db first.
    """
    from upii.core.errors import StorageError
    from upii.ingestion.pipeline import repair_chunk_links
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore

    try:
        db = DB()
        db.init_db()  # migrates the chunks table first, if needed
        report = repair_chunk_links(db, LocalVectorStore())
    except StorageError as e:
        console.print(f"[red]Could not repair chunk links:[/red] {e}")
        raise typer.Exit(code=1)
    console.print(f"Repaired chunk links: {report['added']} added, {report['orphans']} vector rows "
                  "without a document (left as they are).")
    if report["added"]:
        console.print("[dim]Repaired rows have no stored position (chunk_index -1); re-ingest a file "
                      "with --force to restore it.[/dim]")





OVERLAY_MODULES = {"webview": "pywebview", "pynput": "pynput"}


@app.command()
def overlay(
    debug: bool = typer.Option(False, "--debug", help="Turn on the web inspector (development only)."),
):
    """Open the desktop overlay: ask your memory from any app (needs: pip install "upii\\[overlay]")."""
    import importlib.util

    missing = [pkg for mod, pkg in OVERLAY_MODULES.items() if importlib.util.find_spec(mod) is None]
    if missing:
        console.print(f"[red]The overlay needs the optional extra (missing: {', '.join(missing)}):[/red] "
                      'pip install "upii\\[overlay]"   (from source: pip install -e ".\\[overlay]")')
        raise typer.Exit(code=1)
    console.print(f"Memory folder: {os.getcwd()}")
    if sys.platform == "darwin":
        console.print("[dim]macOS: the Cmd+Shift+K hotkey needs this terminal app allowed in System Settings "
                      "> Privacy & Security > Accessibility.[/dim]")
    from upii.overlay.daemon import run_overlay
    run_overlay(debug=debug)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind (default: localhost only)"),
    port: int = typer.Option(8765, "--port", help="Port to listen on"),
    data_dir: Optional[str] = typer.Option(
        None, "--data-dir",
        help="Memory folder (upii.db, vectors, staging.db, .upii_config.yaml). Default: current folder",
    ),
):
    """Run the local HTTP API (needs: pip install "upii\\[api]")."""
    try:
        import uvicorn
        from upii.api.server import create_app, env_allowed_hosts, is_loopback_host, use_data_dir
    except ImportError:
        console.print('[red]The HTTP API needs the optional extra:[/red] pip install "upii\\[api]"')
        raise typer.Exit(code=1)

    # Refuse before loading or binding anything: without a key, anyone who can reach a
    # non-loopback address (or send an allowed host name) could read the memory. The
    # Host check alone does not stop a remote client that sends "Host: localhost".
    if not os.environ.get("UPII_API_KEY"):
        exposed = [h for h in env_allowed_hosts() if not is_loopback_host(h)]
        if not is_loopback_host(host):
            console.print(f"[red]Refusing to serve on {host} without UPII_API_KEY:[/red] anyone who can "
                          "reach this port could read your memory. Set UPII_API_KEY, or bind to 127.0.0.1.")
            raise typer.Exit(code=1)
        if exposed:
            console.print(f"[red]Refusing to serve without UPII_API_KEY while UPII_ALLOWED_HOSTS lets "
                          f"other hosts in ({', '.join(exposed)}).[/red] Set UPII_API_KEY, or list only "
                          "loopback names.")
            raise typer.Exit(code=1)

    root = use_data_dir(data_dir or os.getcwd())

    extra_hosts = []
    if not is_loopback_host(host):
        if host not in ("0.0.0.0", "::"):
            extra_hosts.append(host)
        else:
            console.print("[yellow]Bound to all interfaces: list the hostnames clients will use in "
                          "UPII_ALLOWED_HOSTS, or their requests are rejected.[/yellow]")

    console.print(f"[bold green]UPII API[/bold green] on http://{host}:{port}  "
                  f"(API key: {'on' if os.environ.get('UPII_API_KEY') else 'off'}, "
                  f"answer model: local by default, configured provider '{config.llm_provider}')")
    console.print(f"Memory folder: {root}")
    with console.status("Loading embedding model..."):
        # Load once up front: concurrent first requests would otherwise race to load it.
        from upii.analysis.embeddings import Embedder
        Embedder.get_instance()
    import secrets
    from datetime import datetime, timezone

    from upii import __version__

    instance = secrets.token_hex(16)
    app_ = create_app(allowed_hosts=extra_hosts, instance=instance)
    previous_sigterm = _remove_serve_file_on_sigterm(root, instance)
    try:
        # Lets `upii ask` in this folder reuse this process (see _find_running_server).
        _write_serve_file(root, {
            "pid": os.getpid(), "port": port, "bind": host, "instance": instance,
            "version": __version__, "config_fingerprint": _config_fingerprint(),
            "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    except OSError as e:
        console.print(f"[dim]Could not write {SERVE_FILE} ({e}); upii ask will not reuse this server.[/dim]")
    try:
        uvicorn.run(app_, host=host, port=port, log_level="info")
    finally:
        _remove_serve_file(root, instance)
        if previous_sigterm is not None:
            import signal
            signal.signal(signal.SIGTERM, previous_sigterm)


@app.command()
def ingest(path: str, recursive: bool = False, force: bool = typer.Option(False, "--force", "-f", help="Force re-ingestion of files")):
    """Ingest documents from a path."""
    from upii.storage.db import DB
    from upii.storage.vector import LocalVectorStore
    from upii.ingestion.loader import LocalLoader
    from upii.ingestion.chunker import RecursiveChunker
    from upii.ingestion.pipeline import ingest_documents
    from upii.analysis.embeddings import Embedder

    console.print(f"[bold blue]Ingesting[/bold blue] from {path} (Recursive: {recursive}, Force: {force})")
    
    # 1. Init resources
    db = DB()
    try:
        db.init_db()
    except Exception as e:
        console.print(f"[red]DB Init failed: {e}[/red]")
        return

    vector_store = LocalVectorStore()
    loader = LocalLoader()
    chunker = RecursiveChunker()
    embedder = Embedder() # Lazy load model

    # 2. Walk parsing
    processed_count = 0
    skipped_count = 0
    error_count = 0
    
    # We collect all docs first or yield them? 
    # For a CLI progress bar, yielding is better but we don't know total upfront easily without double scan.
    # Let's just process in stream and print status.
    
    updated_count = 0

    from upii.analysis.nlp import TaskExtractor
    extractor = TaskExtractor()

    def _on_result(result):
        nonlocal processed_count, skipped_count, updated_count
        path_ = result.doc_path or result.doc_id

        if result.status == "skipped":
            console.print(f"Skipping [dim]{path_}[/dim] (Unchanged)")
            skipped_count += 1
            return

        if result.status == "updated":
            console.print(
                f"Updating [green]{path_}[/green] "
                f"[dim](purged {result.removed_chunks} stale chunks)[/dim]"
            )
            updated_count += 1
        else:
            console.print(f"Processing [green]{path_}[/green]")

        chunks = result.chunks or []

        # Extract Tasks
        tasks = extractor.extract(chunks)
        if tasks:
            db.add_tasks(tasks)
            console.print(f"[magenta]Extracted {len(tasks)} tasks[/magenta]")

        processed_count += 1
        logger.info(f"Ingested {path_} ({len(chunks)} chunks, {len(tasks)} tasks)")

    def _on_error(doc, exc):
        nonlocal error_count
        console.print(f"[red]Failed to ingest {doc.path}: {exc}[/red]")
        logger.error(f"Ingestion failed for {doc.path}", exc_info=exc)
        error_count += 1

    # 3-4. Deterministic ingest: dedup (no-op on unchanged), edit cleanup, chunk/embed/
    #      store — all via the shared pipeline. Batched so vectors are written once per
    #      batch rather than once per document, which is what keeps throughput flat as
    #      the index grows.
    ingest_documents(
        loader.load(path), db, vector_store, embedder, chunker,
        force=force, on_result=_on_result, on_error=_on_error,
    )

    console.print(
        f"\n[bold]Summary[/bold]: Processed {processed_count} "
        f"(of which {updated_count} updated), Skipped {skipped_count}, Errors {error_count}"
    )
    
    # Metrics
    try:
        from upii.analysis.metrics import MetricsCollector
        if processed_count > 0:
            MetricsCollector().track_explicit_ingest(processed_count)
    except: pass

@app.command()
def search(query: str, limit: int = 5, time: str = typer.Option(None, help="Time filter: last_week, last_month")):
    """Search for relevant documents."""
    if not os.path.exists(config.db_path):
        console.print("[yellow]No UPII memory found in this folder.[/yellow]")
        console.print("  Run [bold]upii ingest <path>[/bold] to create one.")
        return

    from upii.analysis.search import SearchEngine

    console.print(f"[bold green]Searching[/bold green] for: '{query}' (Time: {time})")

    engine = SearchEngine()
    try:
        results = engine.search(query, time_filter=time, limit=limit)
        
        if not results:
            console.print("[yellow]No results found.[/yellow]")
            return

        for i, chunk in enumerate(results):
            # We assume chunk text is available
            console.print(f"\n[bold]{i+1}.[/bold] [blue]{chunk.doc_hash}[/blue] (Score: N/A)")
            console.print(f"[italic]...{chunk.text.strip()}...[/italic]")
            
    except Exception as e:
        console.print(f"[red]Search failed: {e}[/red]")

@app.command()
def ask(
    question: str,
    debug: bool = typer.Option(False, "--debug", help="Show per-signal fusion scoring"),
    no_answer: bool = typer.Option(
        False, "--no-answer",
        help="Skip LLM generation; show only retrieval (deterministic, reproducible)",
    ),
    w_semantic: Optional[float] = typer.Option(None, "--w-semantic", help="Override semantic fusion weight"),
    w_temporal: Optional[float] = typer.Option(None, "--w-temporal", help="Override temporal fusion weight"),
    w_relational: Optional[float] = typer.Option(None, "--w-relational", help="Override relational fusion weight"),
    min_similarity: Optional[float] = typer.Option(
        None, "--min-similarity", min=0.0, max=1.0,
        help="Override minimum retrieval similarity threshold for abstention (0.0-1.0)",
    ),
):
    """Ask a question using local context (v2 semantic+temporal+relational fusion)."""
    if not os.path.exists(config.db_path):
        console.print("[yellow]No UPII memory found in this folder.[/yellow]")
        console.print("  Run [bold]upii ingest <path>[/bold] to create one.")
        return

    console.print(f"[bold magenta]Asking:[/bold magenta] {question}")

    # A running `upii serve` for this folder answers without loading the ML stack here.
    # --debug and weight overrides need the in-process path (/ask has neither).
    if not debug and w_semantic is None and w_temporal is None and w_relational is None:
        base = _find_running_server()
        if base:
            console.print(f"[dim]{REUSE_LINE} (port {base.rsplit(':', 1)[-1]}, this memory folder).[/dim]")
            try:
                _ask_via_server(base, question, no_answer, min_similarity=min_similarity)
                return
            except _ServerUnavailable:
                console.print(f"[dim]{REUSE_FAILED_LINE}[/dim]")

    from upii.analysis.search import SearchEngine
    from upii.analysis.llm import LocalLLM
    from upii.core.errors import ModelUnavailableError
    from upii.core.types import RankedChunk

    # Per-call weight overrides (None -> fall back to config).
    weights = {"semantic": w_semantic, "temporal": w_temporal, "relational": w_relational}
    weights = {k: v for k, v in weights.items() if v is not None} or None

    # 1. Retrieval
    search_engine = SearchEngine()
    try:
        # Only chunks at or above min_similarity reach the answer; none -> not found.
        eff_min_sim = config.rag_min_similarity if min_similarity is None else min_similarity
        results = search_engine.search(question, limit=config.rag_max_chunks, weights=weights,
                                       min_similarity=eff_min_sim)

        if debug:
            _print_fusion_debug(results, weights)

    except Exception as e:
        console.print(f"[red]Retrieval failed: {e}[/red]")
        return

    # Retrieval-only: skip the (stochastic) LLM and print the cited chunks the
    # answer would have drawn from. Everything above this point is deterministic,
    # so `--no-answer` gives byte-identical output run to run.
    if no_answer:
        if not results:
            console.print("\n[yellow]No relevant context found.[/yellow]")
            return
        console.print("\n[bold]Retrieved context[/bold] [dim](generation skipped)[/dim]:")
        paths = _source_paths(results)
        for i, r in enumerate(results):
            console.print(f"\n[dim]\\[{i+1}][/dim] [blue]{escape(_source_label(r, paths))}[/blue]")
            console.print(f"[italic]{escape(_excerpt(r.text))}[/italic]")
        return

    if not results:
        # Nothing relevant enough: say so instead of asking the model to improvise.
        console.print(f"\n[yellow]Not found in your memory[/yellow] [dim](no passage reached "
                      f"rag_min_similarity {eff_min_sim:.2f}; no model was called)[/dim]")
        return

    # 2. Generation
    try:
        llm = LocalLLM()
        with console.status("[bold green]Thinking...[/bold green]"):
            answer = llm.answer(question, results)

        console.print("\n[bold]Answer:[/bold]")
        console.print(display_answer(answer.text))
        console.print(f"\n[dim]Answered by: {llm.model_label()}[/dim]")
        usage_line = format_usage(getattr(answer, "usage", None))
        if usage_line:
            console.print(f"[dim]{usage_line}[/dim]")
        if answer.found:
            ver_line = format_verification(getattr(answer, "verification", None))
            if ver_line:
                console.print(f"[dim]{ver_line}[/dim]")

        # Only the sources the answer actually cites; none for a not-found answer.
        if answer.found and answer.cited:
            console.print("\n[dim]Sources used:[/dim]")
            paths = _source_paths([results[n - 1] for n in answer.cited])
            for n in answer.cited:
                r = results[n - 1]
                console.print(f"\\[{n}] {escape(_source_label(r, paths))}")
                console.print(f"    [dim]{escape(_excerpt(r.text))}[/dim]")
        elif answer.found:
            # The model answered but cited nothing. Never invent a citation: show the
            # passage retrieval ranked first, labelled as not cited.
            r = results[0]
            paths = _source_paths([r])
            console.print(f"\n[dim]{UNCITED_LABEL}:[/dim]")
            console.print(f"{escape(_source_label(r, paths))}")
            console.print(f"    [dim]{escape(_excerpt(r.text))}[/dim]")

    except ModelUnavailableError as e:
        _print_no_model(str(e))
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red]Generation failed: {e}[/red]")

@app.command()
def sources(
    action: str = typer.Argument(..., help="Action: list, enable, disable, capture, audit"),
    name: Optional[str] = typer.Argument(None, help="Source name (e.g. email, calendar, filesystem)"),
    path: Optional[List[str]] = typer.Option(None, "--path", "-p", help="File or directory path for the source"),
):
    """Manage consent-gated ambient ingestion sources."""
    # Ensure all real sources are registered
    import upii.ambient.watcher
    from upii.ambient.connectors import register_connectors
    register_connectors()
    from upii.ambient.sources import registry
    from upii.core.config import config

    expected_cfg = os.path.join(os.path.dirname(config.db_path), "sources.yaml")
    registry.reload(expected_cfg)

    if action == "list":
        all_sources = registry.get_all()
        table = Table(title="Ambient Sources")
        table.add_column("Name", style="cyan")
        table.add_column("Enabled", style="magenta")
        table.add_column("Paths", style="green")
        table.add_column("Description", style="dim")

        for s in all_sources:
            enabled_str = "[green]Yes[/green]" if s["enabled"] else "[red]No[/red]"
            cfg = s.get("config") or {}
            paths_list = cfg.get("paths") or cfg.get("watch_paths") or []
            paths_str = ", ".join(os.path.basename(p) or p for p in paths_list) if paths_list else "-"
            table.add_row(s["name"], enabled_str, paths_str, s["description"])
        console.print(table)

    elif action == "enable":
        if not name:
            console.print("[red]Please specify a source name.[/red]")
            return
        if name not in registry.sources:
            console.print(f"[red]Error: Source {name} not found[/red]")
            return

        if path:
            abs_paths = [os.path.abspath(p) for p in path]
            if name == "filesystem":
                registry.configure_source(name, {"watch_paths": abs_paths})
            else:
                registry.configure_source(name, {"paths": abs_paths})
        elif name == "filesystem":
            prompted = typer.prompt("Path to watch?")
            registry.configure_source(name, {"watch_paths": [os.path.abspath(prompted)]})

        try:
            registry.enable(name)
            console.print(f"[green]Enabled {name}[/green]")
        except Exception as e:
            console.print(f"[red]Error: {e}[/red]")

    elif action == "disable":
        if not name:
            console.print("[red]Please specify a source name.[/red]")
            return
        try:
            registry.disable(name)
            console.print(f"[yellow]Disabled {name}[/yellow]")
        except Exception as e:
            console.print(f"[red]Error: {e}[/red]")

    elif action == "capture":
        targets = [name] if name else [
            s_name for s_name, src in registry.sources.items() if hasattr(src, "capture")
        ]
        total_staged = 0
        for s_name in targets:
            src = registry.sources.get(s_name)
            if not src:
                console.print(f"[red]Error: Source {s_name} not found[/red]")
                return
            if not hasattr(src, "capture"):
                console.print(f"[yellow]Source '{s_name}' does not support on-demand capture (use 'upii watch').[/yellow]")
                continue
            if not registry.is_enabled(s_name):
                console.print(f"[yellow]Source '{s_name}' is disabled (consent off). Nothing captured.[/yellow]")
                continue
            abs_paths = [os.path.abspath(p) for p in path] if path else None
            count = src.capture(paths=abs_paths)
            total_staged += count
            console.print(
                f"[green]{s_name}:[/green] staged {count} new item(s) into the approval inbox (not searchable until approved)."
            )
        if not name and total_staged == 0 and not any(registry.is_enabled(t) for t in targets):
            console.print("No capture sources enabled. Run 'upii sources enable <name> --path <path>' first.")

    elif action == "audit":
        from upii.ambient.storage import StagingDB
        db = StagingDB()
        try:
            db.init_db()
            logs = db.get_audit_logs()
            if not logs:
                console.print("No audit logs found.")
                return
            
            table = Table(title="Passive Ingestion Audit Log")
            table.add_column("Time", style="dim")
            table.add_column("Source", style="cyan")
            table.add_column("Action", style="bold")
            table.add_column("Details")
            
            for log in logs:
                table.add_row(log['timestamp'], log['source_name'], log['action'], str(log['details']))
            console.print(table)
        except Exception as e:
            console.print(f"[red]Audit log error: {e}[/red]")
            
    else:
        console.print(f"[red]Unknown action: {action}[/red]")

@app.command()
def tasks(
    action: str = typer.Argument("list", help="Action: list, search, done"), 
    arg: str = typer.Argument("", help="Search term or Task ID")
):
    """
    Manage tasks.
    Usage:
      upii tasks list
      upii tasks search "query"
      upii tasks done <task_id>
    """
    from upii.storage.db import DB
    db = DB()
    
    if action == "list":
        tasks = db.get_tasks(status="pending")
        if not tasks:
            console.print("No pending tasks.")
            return
        for t in tasks:
            console.print(f"[bold]{t.task_id[:8]}[/bold]: {t.description} [dim](from {t.source_doc_id[:8]})[/dim]")
            
    elif action == "search":
        tasks = db.get_tasks(search=arg)
        for t in tasks:
            status_color = "green" if t.status == "done" else "yellow"
            console.print(f"[{status_color}]{t.status.upper()}[/{status_color}] [bold]{t.task_id[:8]}[/bold]: {t.description}")
            
    elif action == "done":
        # Argument is ID prefix
        all_pending = db.get_tasks(status="pending")
        # Simple prefix match
        target = next((t for t in all_pending if t.task_id.startswith(arg)), None)
        if target:
            db.update_task_status(target.task_id, "done")
            console.print(f"Marked task [bold]{target.description}[/bold] as done.")
        else:
            console.print(f"[red]Task starting with {arg} not found.[/red]")
            
    else:
        console.print(f"[red]Unknown action: {action}[/red]")

# --- v1.0 Ambient Commands ---
@app.command()
def watch(path: str = typer.Argument(..., help="Path to watch")):
    """Add a directory to ambient monitoring (Opt-in)."""
    from upii.core.features import features
    from upii.ambient.watcher import PollingWatcher
    
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        console.print(f"[red]Path not found:[/red] {abs_path}")
        return

    # Enable if not already
    if not features.is_enabled("ambient_memory"):
        if typer.confirm("Ambient Memory is disabled. Enable it?"):
            features.enable("ambient_memory")
        else:
            console.print("Aborted.")
            return

    features.add_watch_path(abs_path)
    console.print(f"[green]Added to watch list:[/green] {abs_path}")
    console.print("Starting watcher in background... (Ctrl+C to stop)")
    
    # For CLI usage, we might want a 'run' command or just run here blocking
    watcher = PollingWatcher()
    watcher.start()
    try:
        import time
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        watcher.stop()
        console.print("Watcher stopped.")

from typing import Optional
from rich.table import Table

_MISSING = "-"  # table cell with no value


def _inbox_source(event: dict, sdoc: Optional[dict]) -> str:
    """Provenance label for an inbox row: the staged metadata's source_type
    ("calendar"), "fs" for a file capture, or "-" for a deletion or an event with no
    staged doc. Metadata that is not a JSON object counts as a file capture."""
    if event.get("event_type") == "deleted" or not sdoc:
        return _MISSING
    import json
    try:
        meta = json.loads(sdoc.get("metadata") or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    source = meta.get("source_type")
    return source if isinstance(source, str) and source else "fs"


def _preview(text: Optional[str], width: int = 120) -> str:
    """First `width` chars of text, truncated cleanly on a word boundary."""
    if not text:
        return ""
    flat = " ".join(text.split())  # collapse whitespace/newlines
    if len(flat) <= width:
        return flat
    cut = flat[:width]
    # Back off to the last space so we don't slice a word in half.
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut + "…"  # ellipsis


@app.command()
def inbox(
    approve: Optional[str] = typer.Option(None, "--approve", "-a", help="Approve event ID to ingest"),
    reject: Optional[str] = typer.Option(None, "--reject", "-r", help="Reject event ID"),
    list_all: bool = typer.Option(False, "--all", help="List pending + approved + rejected events")
):
    """Manage staged ambient events."""
    from upii.ambient import inbox as inbox_ops
    from upii.ambient.storage import StagingDB

    stg = StagingDB()
    try:
        stg.init_db()  # Ensure DB exists
    except Exception:
        pass

    # --- APPROVE -----------------------------------------------------------
    if approve:
        target = inbox_ops.find_event(stg, approve)
        if not target:
            console.print(f"[red]Event {approve} not found.[/red]")
            return

        short = target['event_id'][:8]
        if target['status'] not in ('approved', 'rejected') and target['event_type'] != 'deleted':
            console.print(f"Approving staged content: [green]{target['file_path']}[/green]")
        res = inbox_ops.approve_event(stg, target)

        if res.outcome == inbox_ops.ALREADY_APPROVED:
            console.print(f"[yellow]Event {short} already approved (no-op).[/yellow]")
        elif res.outcome == inbox_ops.WAS_REJECTED:
            console.print(f"[yellow]Event {short} was rejected; not promoting.[/yellow]")
        elif res.outcome == inbox_ops.DELETION_ACKNOWLEDGED:
            console.print(f"[yellow]Cannot approve a deletion event ({os.path.basename(target['file_path'])}).[/yellow]")
        elif res.outcome == inbox_ops.NO_CONTENT:
            console.print("[yellow]No staged content found for this event.[/yellow]")
        else:
            if res.tasks:
                console.print(f"[magenta]Extracted {res.tasks} task(s)[/magenta]")
            console.print(f"[green]Promoted to long-term memory[/green] ({res.chunks} chunk(s))")
        return

    # --- REJECT ------------------------------------------------------------
    if reject:
        target = inbox_ops.find_event(stg, reject)
        if not target:
            console.print(f"[red]Event {reject} not found.[/red]")
            return
        res = inbox_ops.reject_event(stg, target)
        if res.outcome == inbox_ops.ALREADY_REJECTED:
            console.print(f"[yellow]Event {target['event_id'][:8]} already rejected (no-op).[/yellow]")
        elif res.outcome == inbox_ops.WAS_APPROVED:
            console.print(f"[yellow]Event {target['event_id'][:8]} was already approved into LTM; refusing to reject.[/yellow]")
        else:
            console.print(f"[yellow]Rejected[/yellow] {os.path.basename(target['file_path'])} (staged content purged; kept for audit, not in LTM).")
        return

    # --- LIST --------------------------------------------------------------
    events = stg.get_all_events() if list_all else stg.get_pending_events()
    if not events:
        console.print("Inbox empty." if not list_all else "No events recorded.")
        return

    title = "Ambient Inbox (All)" if list_all else "Ambient Inbox (Pending)"
    table = Table(title=title)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Type", style="magenta")
    table.add_column("Source", style="dim")
    if list_all:
        table.add_column("Status", style="bold")
    table.add_column("File", style="green")
    table.add_column("Preview", style="dim", max_width=60)
    table.add_column("Time", style="dim")

    for e in events:
        sdoc = stg.get_staging_doc_by_event(e['event_id'])
        if e['event_type'] == 'deleted':
            preview = "[deleted]"
        else:
            preview = _preview(sdoc.get('parsed_content') if sdoc else None)
        row = [e['event_id'][:8], e['event_type'], _inbox_source(e, sdoc)]
        if list_all:
            row.append(e['status'])
        row += [os.path.basename(e['file_path']), preview, str(e['detected_at'])]
        table.add_row(*row)

    console.print(table)


@app.command()
def knowledge(
    action: str = typer.Argument("show", help="Action: wipe, show"),
    graph: bool = typer.Option(False, "--graph", help="Render the knowledge graph to a self-contained HTML file"),
    out: str = typer.Option("graph.html", "--out", help="Output path for --graph HTML"),
):
    """Manage / visualise Knowledge Graph entities."""
    from upii.storage.db import DB

    if graph:
        from upii.analysis.graph import write_graph

        db = DB()
        db.init_db()
        data = write_graph(out, db=db)
        n, e = len(data["nodes"]), len(data["links"])
        console.print(
            f"[green]Rendered knowledge graph[/green] to [bold]{out}[/bold] "
            f"[dim]({n} entities, {e} co-occurrence edges)[/dim]"
        )
        if n == 0:
            console.print("[yellow]Graph is empty — ingest documents to populate entities.[/yellow]")
        return

    if action == "wipe":
        if typer.confirm("Are you sure you want to delete ALL entities? This cannot be undone."):
            db = DB()
            db.init_db()
            db.wipe_entities()
            console.print("[green]Knowledge Graph wiped.[/green]")
    else:
        console.print(f"[red]Unknown action: {action}[/red]")



# --- Metrics (Local Telemetry) ---

@app.command()
def metrics(
    action: str = typer.Argument(..., help="show | export"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON format"),
    export_file: str = typer.Option("upii_metrics_dump.json", "--out", help="Output file for export")
):
    """
    Local telemetry insights.
    
    Examples:
        upii metrics show
        upii metrics export --out report.json
    """
    import json
    from rich.table import Table
    from upii.analysis.metrics import MetricsCollector
    
    collector = MetricsCollector()

    # Snapshot current DB stats before showing. Skipped in a folder with no
    # upii.db, so `upii metrics` never creates the memory store.
    if os.path.exists(config.db_path):
        collector.update_db_snapshot()
    
    if action == "show":
        rows = collector.get_history()
        if json_out:
            console.print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        else:
            table = Table(title="Daily Metrics (Last 7 Days)")
            table.add_column("Date", style="cyan")
            table.add_column("Queries", justify="right")
            table.add_column("Ingest (Explicit)")
            table.add_column("Ingest (Passive)")
            table.add_column("Total Docs")
            table.add_column("DB Size (MB)")
            
            for r in rows:
                table.add_row(
                    str(r["date"]),
                    str(r["queries_count"]),
                    str(r["explicit_ingest_count"]),
                    str(r["passive_ingest_count"]),
                    str(r["total_docs_count"]),
                    f"{r['db_size_mb']:.2f}"
                )
            console.print(table)

            # MCP egress audit: recent tool calls MCP clients made (local-only log).
            mcp_calls = collector.get_mcp_calls(limit=10)
            if mcp_calls:
                mtable = Table(title="Recent MCP tool calls (egress audit)")
                mtable.add_column("Time", style="dim")
                mtable.add_column("Tool", style="cyan")
                mtable.add_column("Query")
                mtable.add_column("Chunks", justify="right")
                for c in mcp_calls:
                    q = (c.get("query") or "")
                    q = (q[:40] + "…") if len(q) > 40 else q
                    mtable.add_row(str(c["ts"]), c["tool"], q, str(c["result_count"]))
                console.print(mtable)

    elif action == "export":
        data = collector.export_anonymized()
        with open(export_file, "w") as f:
            json.dump(data, f, indent=2, default=str)
        console.print(f"[green]Exported anonymised metrics to {export_file}[/green]")
    else:
        console.print(f"[red]Unknown action: {action}[/red]")



# --- Founder Demo Mode ---

@app.command()
def write(
    topic: str = typer.Argument(..., help="What to write about"),
    target: str = typer.Option("email", help="Format: email, tweet, linkedin"),
    context_limit: int = 5
):
    """
    Draft content in your style using personal context.
    
    Example: upii write "Project Omega update to Alice"
    """
    from upii.analysis.search import SearchEngine
    from upii.analysis.llm import LocalLLM
    from upii.storage.db import DB

    user = getattr(config, "user_name", "Maddy")
    console.print(f"[bold magenta]Drafting {target}:[/bold magenta] {topic}")

    # 1. Retrieve content context (what to say) via semantic search.
    engine = SearchEngine()
    try:
        results = engine.search(topic, limit=context_limit)
    except Exception as e:
        console.print(f"[red]Context retrieval failed: {e}[/red]")
        results = []

    # 2. Retrieve STYLE context (how I say it) from my own writing only.
    style_examples = []
    try:
        db = DB(); db.init_db()
        style_examples = db.get_chunks_by_author(user, limit=3)
    except Exception:
        style_examples = []
    if not style_examples:
        logger.warning("no style examples found; using neutral tone")
        console.print("[dim]No self-authored style examples found; using a neutral tone.[/dim]")

    # 3. Compose with LLM
    from upii.core.errors import ModelError, ModelUnavailableError
    try:
        llm = LocalLLM()
    except ModelError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    context_str = "\n".join([f"- {r.text}" for r in results]) if results else "No specific context found."
    style_str = "\n".join([f"- {s}" for s in style_examples]) if style_examples else "(no self-authored samples)"

    fmt_hint = {
        "email": "Start with 'Subject: <subject>' on its own line, then a blank line, then the body.",
        "tweet": "A single tweet, under 280 characters, punchy, no hashtags-spam.",
        "linkedin": "A LinkedIn post under 1300 characters. Open with a single-line hook, then the body.",
    }.get(target, "Write clearly and concisely.")

    prompt = f"""
    You are {user}'s personal writing agent. Write as {user}, in the first person.
    Task: Write a {target} about "{topic}".

    Facts / context from my memory (ground the content in these):
    {context_str}

    Samples of my own writing (match this voice and tone):
    {style_str}

    Instructions:
    1. {fmt_hint}
    2. Be concise and authentic; sound like me, not a generic AI.
    3. Do NOT include placeholders like [Your Name]. Sign off as "{user}".
    4. Output ONLY the {target} text, nothing else.

    Draft:
    """

    try:
        with console.status("[bold green]Composing...[/bold green]"):
            draft = llm.generate(prompt)
        draft = _postprocess_draft(draft, target, user, llm)
    except ModelUnavailableError as e:
        console.print(f"[red]No draft: {escape(str(e))}[/red]")
        raise typer.Exit(code=1)
    console.print(Panel(draft, title=f"Generated Draft ({target})", border_style="green",
                        subtitle=f"Answered by: {llm.model_label()}"))


def _postprocess_draft(draft: str, target: str, user: str, llm) -> str:
    """Deterministically shape the LLM draft to the target's contract."""
    import re
    draft = (draft or "").strip()

    if target == "email":
        # Guarantee a 'Subject: ...' first line followed by a blank line + body.
        m = re.search(r"(?im)^\s*subject\s*:\s*(.+)$", draft)
        if m:
            subject = m.group(1).strip()
            body = (draft[:m.start()] + draft[m.end():]).strip()
        else:
            # Synthesize a subject from the first non-empty line.
            first = next((l.strip() for l in draft.splitlines() if l.strip()), "Quick note")
            subject = first[:78]
            body = draft
        return f"Subject: {subject}\n\n{body}".strip()

    if target == "tweet":
        # Re-prompt up to twice to get under 280 chars, then hard-truncate.
        attempts = 0
        while len(draft) > 280 and attempts < 2:
            attempts += 1
            draft = (llm.generate(
                f"Rewrite this as a single tweet under 280 characters. "
                f"Output only the tweet:\n\n{draft}"
            ) or draft).strip()
        if len(draft) > 280:
            cut = draft[:279]
            if " " in cut:
                cut = cut[:cut.rfind(" ")]
            draft = cut + "…"
        return draft

    if target == "linkedin":
        attempts = 0
        while len(draft) > 1300 and attempts < 2:
            attempts += 1
            draft = (llm.generate(
                f"Shorten this LinkedIn post to under 1300 characters, keeping the opening hook. "
                f"Output only the post:\n\n{draft}"
            ) or draft).strip()
        if len(draft) > 1300:
            draft = draft[:1299] + "…"
        return draft

    return draft



if __name__ == "__main__":
    app()

