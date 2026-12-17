import sys

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    """Each process that opens a vector store keeps a lock file open in it until it
    exits (upii.storage.vector). Release this process's locks after every test, before
    any fixture is torn down: a fixture that deletes its temporary store folder cannot
    remove a file that is still open on Windows."""
    vector = sys.modules.get("upii.storage.vector")
    if vector is not None:
        vector._release_all_store_locks()
