import sys

import pytest


@pytest.fixture(autouse=True)
def _release_vector_store_locks():
    """Each process that opens a vector store keeps a lock file open in it until it
    exits (upii.storage.vector). Release this process's locks after every test, so
    tests do not accumulate open files and temporary folders can be removed (Windows)."""
    yield
    vector = sys.modules.get("upii.storage.vector")
    if vector is not None:
        vector._release_all_store_locks()
