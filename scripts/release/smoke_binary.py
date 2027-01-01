#!/usr/bin/env python3
"""Ingest one file and search for it with a built ``upii`` binary.

    python scripts/release/smoke_binary.py dist/upii

Runs in an empty temporary folder with empty model caches, so the first command downloads the
embedding model (about 90 MB). Exits non-zero if a command fails, the sentence is not found, or
the output shows that a helper process was started wrongly. Results are read from stdout only.
"""
import os
import subprocess
import sys
import tempfile

SENTENCE = "A cobalt heron landed on the willow pier in April."
BAD = ("No such option", "resource_tracker", "Traceback (most recent call last)")


def run(binary, args, cwd, env):
    r = subprocess.run([binary, *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=900)
    print(f"$ upii {' '.join(args)}\n{r.stdout}--- stderr\n{r.stderr}(exit {r.returncode})", flush=True)
    found = [b for b in BAD if b in r.stdout + r.stderr]
    if r.returncode or found:
        sys.exit(f"upii {args[0]} failed: exit {r.returncode}, output has {found}")
    return " ".join(r.stdout.split())


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    binary = os.path.abspath(sys.argv[1])
    # Windows can keep a store file open for a moment after the binary exits.
    with tempfile.TemporaryDirectory(prefix="upii_smoke_", ignore_cleanup_errors=True) as work:
        env = {**os.environ, "HF_HOME": os.path.join(work, "hf"),
               "XDG_CACHE_HOME": os.path.join(work, "cache"),
               "SENTENCE_TRANSFORMERS_HOME": os.path.join(work, "st"),
               "COLUMNS": "200", "PYTHONUTF8": "1"}
        with open(os.path.join(work, "sample.txt"), "w", encoding="utf-8") as f:
            f.write(SENTENCE + "\n")
        summary = run(binary, ["ingest", "sample.txt"], work, env)
        if "Processed 1 " not in summary or "Errors 0" not in summary:
            sys.exit("upii ingest did not report one file processed without errors")
        if SENTENCE not in run(binary, ["search", "cobalt heron"], work, env):
            sys.exit("upii search did not return the ingested sentence")
    print("smoke test passed")


if __name__ == "__main__":
    main()
