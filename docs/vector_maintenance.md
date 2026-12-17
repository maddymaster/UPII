# Vector store maintenance

`LocalVectorStore.run_maintenance()` compacts the LanceDB table and removes old table versions. The default
mode keeps every version from the last five minutes, so a search that opened the table just before a write or
a compaction can still read it; use it whenever another process may be using the store. `run_maintenance(offline=True)`
removes every version except the latest at once, which also deletes the data files a search on an older version
is still reading, so that search fails. Use it only for batch runs, from a process of its own.

What offline mode guarantees: every process that opens the store through UPII (`upii serve`, `upii mcp serve`,
the overlay, `upii watch`, and CLI commands such as `upii ingest`, `upii search` and `upii ask`) holds a lock
file in `<store>/locks/` for as long as it runs. Offline maintenance runs only if it can lock every one of them;
if any is held it changes nothing and returns the error `store_in_use`. This depends only on the vector store
folder, not on where `db_path` points or on the `.upii_serve.json` discovery file. A lock file left by a process
that was killed is no longer locked; offline maintenance removes it. While offline maintenance runs it holds
`<store>/maintenance.lock`: a UPII process opening the store waits up to 60 seconds and then stops with an
error. `upii serve` takes its lock before it accepts requests and does not start if it cannot take it (except on a
read-only store, below); the MCP server,
the overlay and the watcher take theirs when they first open the store.

Limits:

- Readers in the same process as the offline maintenance are not detected.
- Tools that open the LanceDB folder directly, without UPII, are not detected.
- A store folder that this account cannot write is opened without a lock, and offline maintenance from this
  account refuses it (`store_read_only`). Another account that can write to it is not stopped by those readers.
  This case is not tested on Windows.
- File locks may not work on network file systems.
- Deleting files in `<store>/locks/` by hand removes the protection for those processes.
