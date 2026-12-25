# fly-vm-tools

One [uv](https://docs.astral.sh/uv/) project holding the small CLI tools used on
a Fly.io coding VM (see the root README). Installed into the VM image as the
`vm-tools` command (see `../Dockerfile`); the VM's OpenCode skills instruct
the agent to run these.

## Commands

```bash
vm-tools mint-gh-token <owner/repo> [--save]
#   Mints a 1-hour GitHub App installation access token scoped to that single
#   repo (enforced by GitHub via the `repositories` mint parameter) and prints
#   it. --save also stores it in the state DB's `tokens` table (keyed by repo).
#   Requested permissions are auto-intersected with the installation's granted
#   permissions, so a minimal `Contents: write` + `Metadata: read` install works
#   (no `Pull requests` grant required; avoids HTTP 422).
#   Needs env: GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY (PEM).

vm-tools token <owner/repo>
#   Prints a usable repo-scoped token: the one stored in the state DB's
#   `tokens` table while it is unexpired, else a freshly minted one (which is
#   stored). This is how agents refresh an expired $GITHUB_TOKEN on a 401
#   (the gh-token skill wraps it).

vm-tools start-work <owner/repo> [branch] (--prompt-file PATH | --task TEXT)
                   [--model REF] [--coding-model REFS]
#   Registers a WORK ITEM (UUIDv4 id generated first; the prompt text is stored
#   in the state DB with status `pending`) and delegates it fire-and-forget:
#   mints a repo-scoped GitHub App token (stored in `tokens`), clones/updates
#   the repo into $VM_WORK_DIR/<repo> (default /root/work), sets the credential
#   helper and verifies auth with `git ls-remote`, creates a worker session
#   rooted at the checkout, pins the coordinator model at creation, pre-flights
#   that the repo's permissions allow `git commit`/`git push` (a deny deletes
#   the session again before any prompt is forwarded), posts the wrapped prompt
#   (worker role, no-delegation rule, push-before-finish, GITHUB_TOKEN refresh
#   rule, ordered coding-model fallbacks, the completion rule) and runs ONE
#   ~15 s health check. No polling, no retries, no "continue work item" path.
#   Prints exactly one JSON line and exits 0 / 1:
#   {"ok": true, "work_item_id": "...", "worker_sid": "ses_...",
#    "state": "running", "model": "...", "coding_models": [...]}
#   {"ok": false, "error": "<brief>", "work_item_id": "..."}
#   --model (default openrouter/tencent/hy4) is the coordinator/planning model
#   pinned on the worker session; --coding-model is a comma-separated ordered
#   fallback list for coding subagents, default
#   openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512.

vm-tools state <METHOD> [flags]
#   JSON access to the shared state DB — the ONE store for work items and
#   their linked sessions, failure notes, per-run cost metrics, task
#   summaries, the server password, the connect pin and the repo-scoped
#   tokens. Used by agents on the VM and by `vibectl` remotely (through
#   `fly machine exec`). Exactly one JSON line per call:
#   {"ok": true, "data": ...} or {"ok": false, "error": "<brief>"}; exit 0/1.
#   `vm-tools state --help` lists the methods: migrate, schema-version,
#   get-state/set-state, get-pin/set-pin, get-token/set-token,
#   create-work-item, get-work-item, set-status, list-work-items,
#   link-session, links-for, add-failure, list-failures, add-run, list-runs,
#   put-summary, get-summary. Migrations normally run at VM boot
#   (entrypoint.sh); data methods lazily ensure the schema, while
#   `schema-version` is a pure read (it reports the raw version, 0 for an
#   unmigrated DB, so the local side can refuse an unknown/newer schema).

vm-tools watch [--idle-minutes 15] [--max-uptime-hours 12] [--port 4096]
               [--poll-seconds 30]
#   Idle watcher (started by entrypoint.sh). Polls the OpenCode API and stops
#   the machine via /.fly/api when no session is running and none was updated
#   within the idle window, with a hard max-uptime backstop (12 h).
#   A live connect pin in the state DB (`state` table: expiry + boot_id,
#   written by `vibectl connect`) makes the VM busy so a connected client is
#   never cut off; expired pins and pins from an earlier boot are ignored.
#   Right before stopping it records one `metric_runs` row in the state DB
#   with the run's total OpenCode LLM cost (sum of per-session `cost`), the
#   per-session breakdown, start/stop times and the stop reason
#   (idle|max_uptime). `vibectl metrics` displays all past runs.
```

Env overrides (for running outside the VM): `VM_WORK_DIR`, `VM_STATE_DIR`,
`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`. `IDLE_MINUTES`, `MAX_UPTIME_HOURS`
and `OC_PORT` set the watcher defaults.

## Dev

```bash
uv sync                 # create .venv + lockfile
uv run vm-tools --help
uv run pytest           # unit tests (permission intersection, watcher pin/metrics)
```
