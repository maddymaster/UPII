"""Shared fixtures for the offline bench tests.

run.py refuses to start on a dirty tree. Tests that drive a whole run with fake models
run inside a checkout that is being edited, so by default they see a clean tree; the
tests of the refusal itself (test_preregistration.py) ask for ``real_tree_check`` and use
a temporary git repository instead.
"""

from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run as runner  # noqa: E402

REAL_GIT_DIRTY = runner.git_dirty


@pytest.fixture(autouse=True)
def clean_tree(request, monkeypatch):
    if "real_tree_check" in request.fixturenames:
        return
    monkeypatch.setattr(runner, "git_dirty", lambda path: False)


@pytest.fixture
def real_tree_check(monkeypatch):
    """Keep run.py's real git check (the autouse stand-in is skipped for this test)."""
    monkeypatch.setattr(runner, "git_dirty", REAL_GIT_DIRTY)
    return REAL_GIT_DIRTY
