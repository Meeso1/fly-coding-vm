# shared

The `shared` package holds the VM's persistent state layer: the
datastore-independent `StateStore` interface, the `SqliteStore`
implementation used on the VM, and the migrations that create and backfill
the SQLite database. It is imported by both `vm-tools` (in the VM image) and
`vibectl` (local only, through its `ExecStore` adapter), and is declared as
a path dependency in both projects' `pyproject.toml`:

```toml
dependencies = [..., "shared"]

[tool.uv.sources]
shared = { path = "../shared" }
```

Python ≥ 3.11, stdlib only. Run the tests with `uv run pytest` here.

## Layout

| Module | Role |
|---|---|
| `interface.py` | `StateStore` (ABC): the domain methods and their return shapes |
| `schema.py` | `CURRENT_SCHEMA_VERSION`, `$VM_STATE_DIR` / `$VM_SUMMARIES_DIR` defaults, `DEFAULT_DB_PATH` |
| `db.py` | `connect()`: one short-lived connection, WAL, `PRAGMA foreign_keys=ON`, dir 0700 / file 0600 |
| `store.py` | `SqliteStore`: plain SQL, one connection per operation, no ORM |
| `migrate.py` | `add_migration`, `migrations`, `migrate`: version validation + the single-transaction runner |
| `migrations/` | `mNNNN_*.py` modules, discovered via `pkgutil`; each self-registers with `add_migration` |

`shared.migrations` is the **function** `migrations()` (exported by
`shared/__init__.py`); the `migrations/` package itself is imported there for
discovery only — use `from shared.migrations import m0002_backfill` to reach a
module.

## Database

`$VM_STATE_DIR/state.db` (default `/data/state/state.db`), WAL mode, file
mode 0600, directory 0700. Tables: `schema_version`, `state`, `tokens`,
`work_items`, `work_item_sessions`, `failures`, `metric_runs`, `summaries`
(see `PLAN-work-items.md` §4 for the columns).

- Migrations run on VM boot (`vm-tools state migrate`) and are idempotent;
  the store never migrates itself and the local side never migrates.
- The runner wraps the whole run in one `BEGIN IMMEDIATE` transaction and
  updates `schema_version` after each step; any exception rolls everything
  back. `Connection.executescript()` is never used (it implicitly commits).
- Every connection waits up to `BUSY_TIMEOUT_S` (30 s) for a lock held by
  another connection (the watcher, a concurrent `fly machine exec` call).
  The few lock waits that bypass that timeout (the switch to WAL mode, a
  `BEGIN IMMEDIATE` on a fresh DB) are retried briefly by
  `db.retry_while_locked`, so concurrent runners serialize instead of
  failing with "database is locked".
- Versions start at 1 and must be contiguous and unique; a shipped migration
  is never edited — add the next `mNNNN_*.py`.
- `m0002_backfill` reads the retired loose files (`metrics.jsonl`,
  `summaries/*.md`, `opencode_password`, `started_at`, `connect-pin`) into
  the DB, defensively and idempotently, and never modifies them. `gh_token`
  is deliberately not backfilled; `vibectl pin.py` clears the pin with
  `vm-tools state set-pin --expiry 0 --boot-id <current boot_id>`.

## CLI

`vm-tools` exposes the store as `vm-tools state <METHOD>`, printing exactly
one JSON line (`{"ok": true, "data": ...}` / `{"ok": false, "error": ...}`,
exit 0/1); see `vm-tools/src/vm_tools/state.py` for the method table and
`vibectl`'s `ExecStore` for the remote adapter. Besides the boot migration,
every method except `migrate` lazily ensures the schema exists (one cheap
version read), so the CLI also works on a fresh DB; a newer schema is never
touched.