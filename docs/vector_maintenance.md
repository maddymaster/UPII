# Vector store maintenance

`LocalVectorStore.run_maintenance()` compacts the LanceDB table and removes old table versions. The default
mode keeps every version from the last five minutes, so a search that opened the table just before a write or
a compaction can still read it; use it whenever `upii serve` (or any other process) may be using the same memory
folder. `run_maintenance(offline=True)` removes every version except the latest at once, which also deletes
the data files a search on an older version is still reading, so that search fails. Use it only for batch runs
with nothing else using the folder. It refuses to run, and changes nothing, while a `upii serve` is running for
the same memory folder; if a server stopped without removing `.upii_serve.json`, delete that file and run it again.
