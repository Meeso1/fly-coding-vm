# fly-coding-vm

A Fly.io Machine that acts as a remote vibe-coding VM. Provision, update and
control any number of instances with `vibectl init <app>` / the other vibectl
commands; one checkout can manage several VMs (one `<app>.env` per instance,
`source` the one you want to talk to):

- **Image/config are fully deterministic** from this repo: `Dockerfile` +
  `fly.toml`, deployed with `fly deploy` (build via Depot is free; the image
  lands in Fly's registry and the Machine is updated to it).
- **OpenCode server runs on the VM** (`opencode serve`, port 4096). You connect
  from your local machine over Fly's WireGuard private network:
  `fly proxy <local>:4096 -a <app>` + `opencode --server http://127.0.0.1:<local>`
  (TUI), the web UI at the same address, or plain `curl -u opencode:$PW`. vibectl
  picks `<local>` automatically (or pin it with `OC_PORT`).
- **No public ports.** `fly.toml` defines no services, so nothing is reachable
  from the internet. Access is WireGuard-only (flyctl auth to your org) *plus*
  the OpenCode server password (Basic auth / pairing). Two layers.
- **Self-stopping:** `vm-tools watch` (python, from the `vm-tools/` directory)
  polls the OpenCode API every 30 s — `GET /api/session/active` plus fully
  cursor-paginated `GET /api/session` — and stops the machine via the in-guest
  Machines API unix socket (`/.fly/api`) when no session is running and none
  was updated for `IDLE_MINUTES` (default 15 min), with a hard
  `MAX_UPTIME_HOURS` (default 12 h) backstop. Compute is billed per second, so
  this keeps cost at ~$0.4–1.8 per 8 h of coding (shared-cpu-8x/8 GB in `iad`).
  While `vibectl connect` runs, a freshness pin on `/data` keeps the watcher
  from stopping the VM (the max-uptime backstop still applies). Right before
  stopping, the watcher writes one `/data/state/metrics.jsonl` line with the
  run's total OpenCode LLM cost; `vibectl metrics` shows every past run.
- **Sessions:** prompts go to a *global* session in `$HOME` (`/root`). For repo
  work, the agent uses the **start-repo-work** skill, which runs
  `vm-tools start-work <owner/repo>` (clones into `/root/work/<repo>`) and then
  creates a **new session rooted at the repo** (`location.directory`), so the
  repo's own `AGENTS.md` / `.opencode/skills` apply. Before forwarding the task
  it pre-flight-checks (`POST /api/session/{id}/permission`) that the repo's
  OpenCode permissions allow `git commit` + `git push` — if not, the session is
  deleted again and the user is told. The image also ships
  `/root/work/.opencode/opencode.jsonc` allowing shell `git push`, which
  overrides any repo-level *direct* `opencode.jsonc` push-deny (`.opencode`
  configs win over direct ones) so unpushed work is never stranded. The global
  session stays in
  `$HOME` as the entrypoint. Idle detection looks at *all* sessions, so several
  repo sessions can run in parallel; the VM stops only when everything is
  idle. Rootfs is wiped on stop, so repos are *not* kept on the volume —
  everything is pushed to GitHub. The `/data` volume (5 GB) only holds watcher
  state, logs, the server password, the GitHub token, and the OpenCode data dir
  (symlinked from `~/.local/share/opencode`, so session history survives).
- **GitHub access via a GitHub App** installed on "only select repositories";
  `vm-tools mint-gh-token` mints a 1 h installation token scoped to a *single*
  repo at mint time (`repositories: [...]` param — enforced by GitHub).

## Prereqs (local machine)

```bash
brew install flyctl        # or: curl -L https://fly.io/install.sh | sh
fly auth login
uv tool install ./vibectl  # or: uvx --from ./vibectl vibectl --help
# opencode CLI locally as well (to connect with --server)
```

## One-time setup

```bash
cd <this repo>

# 1. create a GitHub App first (see "GitHub App setup" below); you'll need the
#    App id + a private key (.pem) for the secrets below.

# 2. provision app + volume + secrets and write the env file:
vibectl init my-vm                     # app name must be globally unique
#   useful flags:
#     --region fra                      # default: fly.toml's primary_region (iad)
#     --volume-size 5                   # /data volume GB
#     --pem ~/Downloads/app.private-key.pem
#     --github-app-id 123456 --openrouter-key sk-or-...
#   Missing flags fall back to matching env vars ($GITHUB_APP_ID,
#   $GITHUB_APP_PRIVATE_KEY, $OPENROUTER_API_KEY); anything missing is skipped
#   (add later with fly secrets set). OPENCODE_PASSWORD is generated into both
#   the env file and the Fly secret; --password reuses one instead.
#   --deploy deploys right away; --env-file PATH writes elsewhere. An existing
#   <app>.env is never overwritten (delete it to retry).

# 3. configure your shell (exports FLY_APP + FLY_REGION + OPENCODE_PASSWORD):
source my-vm.env

# 4. build + deploy (machine starts running — stop it if you don't need it yet)
vibectl deploy
vibectl stop         # deploy starts the machine; the watcher stops it when idle
```

`<app>.env` and `<app>.port` are gitignored (`*.env`, `*.port`); the env file
holds real secrets — never commit it. `source` the env file written by
`vibectl init` before other commands (e.g. `source my-vm.env`).

Region and VM size come from `fly.toml` (`primary_region = "iad"`,
shared-cpu-8x/8 GB); `FLY_REGION` (set by `init --region`) picks the deploy
region and `--volume-size` sets the volume. `fly.toml` is never modified by
vibectl.

<details>
<summary>Manual equivalent (what <code>vibectl init</code> runs)</summary>

```bash
fly apps create my-vm
fly volumes create data --region iad --size 5 -a my-vm
fly secrets set -a my-vm \
  OPENCODE_PASSWORD="$(openssl rand -hex 24)" \
  OPENROUTER_API_KEY="sk-or-..." \
  GITHUB_APP_ID="123456" \
  GITHUB_APP_PRIVATE_KEY="$(cat ~/Downloads/app.private-key.pem)"
fly deploy -a my-vm              # only with --deploy
```
</details>

`vibectl deploy` can be rerun at any time after changing the Dockerfile,
`entrypoint.sh`, `skills/`, `home/` or `vm-tools/`. Each run builds from a fresh
temp copy and updates the running machine to the new image — no separate
"redeploy" command is needed. It starts the machine; stop it if you won't use it
yet.

```bash
vibectl deploy          # `fly deploy -a $FLY_APP`; then `vibectl stop` if idle
```

## Local CLI (vibectl)

`vibectl/` is a small **local-only** uv CLI (NOT installed in the Docker image). It
runs on the machine where `flyctl` lives, wraps the fly commands below, resolves
the machine id automatically, and owns the `fly proxy` child process — so you no
longer type the machine id or run `fly proxy ... &` by hand.

Install (from this repo):

```bash
uv tool install ./vibectl             # or: uvx --from ./vibectl vibectl --help
uv tool install --reinstall ./vibectl  # after editing vibectl/
```

`vibectl init` writes `<app>.env` (gitignored); `source` it to export:

```bash
# my-vm.env
export FLY_APP=my-vm
export FLY_REGION=iad               # deploy region (set with `init --region`)
export OPENCODE_PASSWORD="..."      # recover with: vibectl password
# export OC_PORT=5000               # optional proxy port; default: auto free port (<app>.port)
# export FLY_MACHINE_ID=...         # optional; auto-resolved from `fly machine list --json`
```

| Var | Required | Default | Used for |
|---|---|---|---|
| `FLY_APP` | yes | — | app name in every `fly -a ...` command |
| `FLY_REGION` | no | `fly.toml`'s `primary_region` | deploy region (set by `init --region`) |
| `FLY_MACHINE_ID` | no | auto (`fly machine list -a $FLY_APP --json` `[0].id`) | start/stop/status/exec/password |
| `OC_PORT` | no | auto free port (recorded in `<app>.port`) | local proxy port + API base URL `http://127.0.0.1:$OC_PORT` |
| `OPENCODE_PASSWORD` | connect / prompt / sessions | — | Basic auth + passed to `opencode --server`; if missing, run `vibectl password` |

Commands — add `--dry-run` **before** the command to print the `fly`/`curl`
equivalents instead of running them (works without flyctl or a live app);
add `-v`/`--verbose` to also echo the raw (redacted) output of the invoked
commands (by default it is only persisted, see below); add `--plain` to
disable Rich colors/spinners (also via `NO_COLOR` or `VIBECTL_PLAIN`):

```bash
vibectl start             # start the machine + wait until started (id auto-resolved)
vibectl stop              # stop the machine
vibectl status            # ONE line: "<app> (<vm name> <id>): <state>" (--json for scripting)
vibectl config            # VM configuration table: guest/mounts/image/restart policy (--json)
vibectl events            # VM event log (--range start:end, --lines N, --json)
vibectl logs              # fly logs -a $FLY_APP (streamed through a vibectl renderer)
vibectl logs --watcher    # tail -n 100 /data/logs/watcher.log via fly machine exec
vibectl exec -- <cmd>     # run one remote command (single string after --, NO shell)
vibectl password          # recover OPENCODE_PASSWORD from /data/state/opencode_password
vibectl connect           # start fly proxy + local `opencode --server`; keeps the VM awake while attached
vibectl connect --web     # open the web UI instead (Ctrl-C stops the proxy); alias: vibectl proxy
vibectl prompt "..."      # create a session + POST /api/session/{id}/prompt through the proxy
vibectl sessions          # GET /api/session (per-session cost column; --json for raw output)
vibectl messages <sid>    # one session's metadata + full conversation, oldest first
                          #   (--json raw, --full no truncation, --range start:end)
vibectl metrics           # show per-VM-run LLM cost from /data/state/metrics.jsonl
vibectl deploy            # fly deploy -a $FLY_APP (rerunnable any time)
```

**`status`/`config`/`events` read structured data** (from `fly machine list
-a $FLY_APP --json`) — never a parse of `fly machine status` text:

- `status` prints exactly one line, colored: **on** (green) = running and
  healthy, **off** (red) = stopped, **yellow** = up-but-degraded or
  transitional (the concrete reason: `starting`, `host unreachable`,
  `cordoned`, …), **missing** (gray) = destroyed / no such app or machine.
  `--json` prints one JSON object.
- `config` shows the VM configuration (app, name/id, region, state, image,
  cpu kind/cpus/memory, mounts, private IP, process group, restart policy,
  created/updated) — but **no** events (those moved to `events`).
- `events` shows the machine event log (time, state, event, source, and
  `exit_code`/`requested_stop`/`oom_killed` info) with range filtering:
  `--range start:end` (1-based inclusive, empty side = first/last — same
  semantics as `vibectl messages --range`), `--lines N` (the most recent N),
  `--json`.

**Output model:** invoked commands' raw stdout/stderr is always captured and
persisted (redacted) to `logs/vibectl-<app>/commands/*.log` — it is **not**
echoed by default. Streaming commands (`logs`, `logs --watcher`, `exec`,
`deploy`) print a **vibectl-formatted** stream (a middle layer colors and
prefixes the lines — the raw flyctl output is never propagated as-is);
`-v`/`--verbose` additionally echoes the raw (redacted) captured output and
the command-log path. Command data stays on stdout (`--json` is pure JSON);
interactive runs show a SINGLE updating status line on stderr (spinner +
current step) which is replaced by the command's final result — intermediate
steps update it in place and leave no lines behind. `--plain` (or
`NO_COLOR`/`VIBECTL_PLAIN`/non-TTY) disables the Rich decoration; errors
always print, just without ANSI.

**Fail fast, per command:** each command checks its preconditions before
doing anything (e.g. `exec`/`password`/`metrics` need a *running* VM,
`connect` also needs the password, `start`/`stop` need an existing machine —
`status` degrades to a gray `missing` line instead). When one fails, the
error is a short **command-specific** line (`✗ vibectl <command>: <what to
do>` — e.g. a stopped VM suggests `vibectl start` *and re-running that
command*), plus the likely cause, a fix hint and the persisted full-output
path; the underlying flyctl text is never the headline.

`vibectl exec -- ...` joins your argv into the single string `fly machine exec`
expects after `--` (it word-splits it and runs it **without a shell**). For
pipes/compound commands wrap it: `vibectl exec -- sh -c 'tail -n 100
/data/logs/watcher.log | grep stop'`. `vibectl connect` starts `fly proxy`, waits
for the local port, runs the TUI/web UI, and terminates the proxy when it exits.
While connected, vibectl pins the VM on `/data` so the idle watcher cannot stop
it (removed on exit; `--dry-run` just prints the `fly machine exec` equivalents).

Every command appends a timestamped, secret-redacted line to
`logs/vibectl-<app>.log` in the invoking folder (next to `<app>.env`/
`<app>.port`): fly commands, OpenCode API calls, exit codes and events (proxy,
machine start/stop, deploy, session created, errors). `--dry-run` is logged too,
tagged `[DRY]`. The **full** captured stdout/stderr of every invoked command
is additionally persisted (redacted, mode 0600) under
`logs/vibectl-<app>/commands/` — pointed at from the activity log and by
error messages (`full output: <path>`). `sensitive` commands (`vibectl
password`, `fly secrets set`) never persist their output or argv secrets.
Set `VIBECTL_LOG_DIR` to relocate the `logs/` dir.

## Daily usage

```bash
source my-vm.env              # FLY_APP, FLY_REGION, OPENCODE_PASSWORD (from vibectl init)

vibectl start                  # start + wait; machine id resolved automatically
vibectl connect                # proxy + local TUI in ONE process; exiting the TUI kills the proxy
# ...or: vibectl connect --web  # opens the web UI in a browser (Ctrl-C stops proxy)

# from another terminal (the proxy stays owned by `vibectl connect`):
vibectl prompt "Work on owner/repo: <task> (use the start-repo-work skill)"
vibectl sessions               # each entry has location.directory, time, cost, tokens
vibectl messages <sid>         # inspect one session's conversation, e.g. a failed worker
vibectl metrics                # per-VM-run LLM cost (start/stop, reason, total, per-session)
vibectl status
vibectl logs                   # or: vibectl logs --watcher
vibectl password               # recover the password if lost
vibectl exec -- sh -c 'tail -n 100 /data/logs/watcher.log | grep stop'

vibectl stop                   # manual stop (the watcher usually does this)
vibectl deploy                 # rerunnable any time after changing the image files
```

The watcher stops the VM when all sessions have been idle for 15 min (or after
12 h max uptime); reading results between prompts, or staying attached with
`vibectl connect`, does not stop it. Each stop records the run's total LLM cost
in `/data/state/metrics.jsonl` (read it with `vibectl metrics`).

## Session flow (global session → delegated worker sessions)

1. You connect (TUI/web/API) and prompt the **global session** in `/root`.
2. The global session loads the **start-repo-work** skill — this is a
   **delegation** step, not where the work happens. It is the **only** session
   allowed to use that skill: `vm-tools start-work owner/repo` clones into
   `/root/work/<repo>`, then it creates a NEW **worker** session with
   `location.directory = /root/work/<repo>`, marks it (title `<repo> (worker)`), pre-flight-checks via
    `POST /api/session/{id}/permission` that the repo's permissions allow shell
    `git commit`/`git push` (if not: the session is deleted again and the user
    is informed — no task is forwarded),
   attaches a persistent `worker-no-delegate` instruction entry forbidding
   `start-repo-work` in worker sessions, and forwards the task prompt
   (`POST /api/session/{id}/prompt` with `{"text": ...}` that states the worker
   role and the no-delegation rule).
3. The global session replies with the new session ID and **does NOT wait or
   poll** — it continues its own work or disconnects. Results can be read any
   time via `GET /api/session/{id}/message`. If a session's directory is not
   `/root` (i.e. it lives under `/root/work/...`), it is a **worker** and must
   **refuse** to run `start-repo-work` — it just does the work. The repo's own
   `AGENTS.md`, `.opencode/skills`, etc. apply in the worker session; you can
   watch/steer it from your local client (session list shows all locations).
4. The watcher stops the VM when **no** session is running anywhere and none
   was updated within the idle window — so multiple repo sessions are fine and
   reading results between prompts does not stop the VM. "Delegate and let go"
   is safe: the worker keeps the VM alive while it runs.

## GitHub App setup (repo-scoped agent access)

1. **Create the app**: github.com → Settings → Developer settings → GitHub Apps →
   *New GitHub App* (or your org → Settings → Developer settings → GitHub Apps).
   - Name it e.g. `my-vm-app`. Disable the webhook (not needed).
   - **Repository permissions**: `Contents: Read and write`, `Metadata: Read`
     (auto). `Pull requests: Read and write` is **optional** (only if agents
     open PRs) — `vm-tools mint-gh-token` auto-intersects requested permissions
     with the installation's grants, so a minimal `Contents: write` +
     `Metadata: read` install works without it (no HTTP 422).
     No account/organization permissions.
   - *Where can this app be installed?* → **Only on this account** (or your org).
   - Save the **App ID**; click **Generate a private key** and download the `.pem`.
2. **Install on select repos only**: app page → *Install* → **Only select
   repositories** → pick the repos agents may touch → Install. (Avoid
   "all repositories" — it silently covers future repos.)
3. Put `GITHUB_APP_ID` + the PEM as Fly secrets (setup step 2). On the VM,
   `vm-tools start-work owner/repo` / `vm-tools mint-gh-token owner/repo --save`
   mint a 1 h token scoped to just that repo.

**Force pushes:** there is no per-app "no force push" toggle — use **branch
protection** on each repo: Settings → Branches → add rule for `main` → leave
*Allow force pushes* **unchecked** (blocked by default) and *Allow deletions*
unchecked; optionally enable *Do not allow bypassing the above settings* and use
*Restrict who can push* to name the app. The app bot is not a repo admin, so
the rule applies to it; normal (non-force) pushes and PR merges still work.
(Newer alternative: repository **rulesets**, same settings.)

## Cost notes

- Fly.io has **no spending limit / hard cap and no billing alerts** (per
  [Cost Management](https://docs.fly.io/about/cost-management): "free
  allowances don't cap your bill… We don't support billing alerts (yet)").
  Controls are: the watcher/self-stop (this repo), checking the dashboard's
  "current month to date" bill, and keeping the volume small.
- At shared-cpu-8x/8 GB in `iad`: ~$0.0744/h while running → roughly
  **$0.36–$1.79 per 8 h of coding** depending on idle handling; standing costs
  are the volume ($0.15/GB/mo → $0.75 for 5 GB) + stopped rootfs
  ($0.15/GB/mo). Region `fra` would be ×1.154 on compute.
- **LLM cost (free to observe):** every stop appends one
  `/data/state/metrics.jsonl` line with the sum of per-session `cost` values
  from the OpenCode API (plus a per-session breakdown, run start/stop times and
  the stop reason `idle`/`max_uptime`). `vibectl metrics` prints all past runs;
  `vibectl sessions` shows each session's `cost`. The OpenCode data dir persists
  on `/data`, so the recorded total is cumulative — subtract two lines to get a
  single run's spend. Fly compute billing is not exposed by the in-guest
  Machines API socket, so it is intentionally not tracked here.

## Observability

- **Agent summaries:** when a task finishes, the session writes a short,
  high-level summary (non-obvious decisions and gotchas, not a code-change
  list) to `/data/summaries/<session-id>.md`. `/data` persists across VM
  stop/start.
- **Activity log:** `logs/vibectl-<app>.log` in the invoking folder records
  every command, API call, exit code and event (secret-redacted); `--dry-run`
  included.
- **Cost:** `vibectl metrics` for per-run totals, `vibectl sessions` for
  per-session cost, and `/data/state/metrics.jsonl` on the volume.
