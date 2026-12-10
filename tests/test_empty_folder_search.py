"""T-053: upii ask/search must not create a store in an empty folder."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

EXPECTED = "No UPII memory found in this folder."


def _run(cmd_args, cwd):
    # Replace the first element (typically 'python') with the running interpreter.
    cmd_args[0] = sys.executable
    return subprocess.run(
        cmd_args, capture_output=True, text=True, cwd=cwd, env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")},
    )


def _has_store_files(cwd):
    """Return True if any store artifacts exist in cwd."""
    for name in ("upii.db", "staging.db"):
        if os.path.exists(os.path.join(cwd, name)):
            return True
    vectors = os.path.join(cwd, "upii_vectors")
    if os.path.isdir(vectors):
        return True
    # Check for .upii config
    if os.path.isdir(os.path.join(cwd, ".upii")):
        return True
    return False


def _files_before(cwd):
    """Snapshot set of files in cwd."""
    return {f for f in os.listdir(cwd) if not f.startswith(".")}


def test_ask_in_empty_folder():
    with tempfile.TemporaryDirectory() as d:
        before = set(os.listdir(d))
        res = _run(["python", "-m", "upii.cli", "ask", "hello"], cwd=d)
        assert res.returncode == 0
        assert EXPECTED in res.stdout or EXPECTED in res.stderr
        assert "--data-dir" not in res.stdout and "--data-dir" not in res.stderr
        assert not _has_store_files(d), (
            f"upii ask created store files: {[f for f in os.listdir(d) if f not in before]}"
        )


def test_search_in_empty_folder():
    with tempfile.TemporaryDirectory() as d:
        before = set(os.listdir(d))
        res = _run(["python", "-m", "upii.cli", "search", "hello"], cwd=d)
        assert res.returncode == 0
        assert EXPECTED in res.stdout or EXPECTED in res.stderr
        assert "--data-dir" not in res.stdout and "--data-dir" not in res.stderr
        assert not _has_store_files(d), (
            f"upii search created store files: {[f for f in os.listdir(d) if f not in before]}"
        )


def test_ingest_still_creates_store():
    """Ingest on an empty folder should still create the store."""
    with tempfile.TemporaryDirectory() as d:
        # Create a simple doc to ingest
        test_file = os.path.join(d, "test.txt")
        with open(test_file, "w") as f:
            f.write("This is a test document for memory ingestion.")

        res = _run(["python", "-m", "upii.cli", "ingest", test_file], cwd=d)
        assert res.returncode == 0
        assert os.path.exists(os.path.join(d, "upii.db"))
