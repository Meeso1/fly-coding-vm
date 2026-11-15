# vibectl

Local-only CLI of the [fly-coding-vm](../README.md) repo: **one-time setup**
(`init`) and **day-to-day control** (start/stop/exec/connect/…) of a coding VM
on Fly. Runs on **your** machine (where `flyctl` is installed); it is
deliberately **not** part of the Docker image. See the root README's "Local CLI
(vibectl)" section for the full command list and env vars.

`source` the env file written by `vibectl init` (e.g. `source my-vm.env`) before
other commands; it exports `FLY_APP`, optional `FLY_REGION`, `FLY_MACHINE_ID`,
`OC_PORT` and `OPENCODE_PASSWORD`. Deploys run from a throwaway temp copy of the
build context and can be rerun any time. The local `fly proxy` port is
auto-picked (and recorded in `<app>.port`) unless `OC_PORT` is set.

```bash
uv tool install ./vibectl                 # or: uvx --from ./vibectl vibectl --help
uv run --project vibectl vibectl --help     # run from source without installing
vibectl --dry-run start                   # print the fly commands (no flyctl needed)
```

## What's new

- **Structured commands, adapters, typed results:** every fly/OpenCode
  operation goes through the adapters in `adapters.py`, which return typed
  `Result` values (`result.py`, with an `ErrorKind` per failure) instead of
  raising. Commands render their own output — never flyctl's text.
- **Per-command log of invoked commands:** the full (redacted) stdout/stderr
  of every invoked command is persisted to
  `logs/vibectl-<app>/commands/<ts>-<slug>.log` (mode 0600). By default
  **nothing raw is echoed**; `-v`/`--verbose` echoes the redacted captured
  output plus the log path. `sensitive` commands (`vibectl password`,
  `fly secrets set`) persist no output at all.
- **`status` is ONE line:** `my-vm (cold-dawn-7673 8edd222b): on` — green
  `on`, red `off`, yellow for degraded/transitional (concrete reason), gray
  `missing`. `--json` for scripting. VM **configuration** (`vibectl config`)
  and the **event log** (`vibectl events`, with `--range start:end` /
  `--lines N`) are separate commands; all three read structured
  `fly machine list --json`, never `fly machine status` text.
- **Fail fast with per-command errors:** each command checks its
  preconditions (`preconditions.py`) first — e.g. `exec`/`password`/
  `metrics` need a *running* VM, `connect` also the password — and failures
  print a short **command-specific** message (`command_errors.py`: the same
  stopped VM says "…then re-run `vibectl password`" vs "…re-run
  `vibectl exec ...`"), plus cause/hint/full-output path. Checks (and the
  machine-info lookup they share, one memoized `fly machine list --json`)
  are skipped entirely in `--dry-run`.
- **Friendly failures:** every fly/OpenCode command vibectl runs is captured
  (no raw passthrough). When one fails, vibectl prints a translated error —
  likely cause(s) plus concrete fixes (`fly auth login`, `source <app>.env`,
  `fly doctor`, …) — with the redacted raw output appended. The activity log
  still records the exact `-> exit N` lines.
- **Rich status output:** interactive terminals show ONE updating status
  line on **stderr** (spinner + current step); each fly step updates that
  same line in place and leaves nothing behind, and the command's final
  result replaces it. Command data stays on **stdout**, so pipes and
  `--json` see pure output. `--plain` (or `NO_COLOR`/
  `VIBECTL_PLAIN`/non-TTY) disables all decoration; errors always render,
  just without ANSI. `logs`/`exec`/`deploy` stream through a vibectl
  **renderer** (colored/prefixed middle layer — never a raw passthrough).
- **Logging:** every fly command, OpenCode API call, exit code and important
  event (proxy start/stop, machine start/stop, deploy, session created, errors)
  is appended, timestamped and secret-redacted, to
  `logs/vibectl-<app>.log` in the folder you invoke vibectl from. Stdout data
  is unchanged and `--dry-run` is logged too (tagged `[DRY]`). Override the
  location with `VIBECTL_LOG_DIR`.
- **No idle-stop while connected:** `vibectl connect` / `proxy` (incl. `--web`)
  pins the VM on `/data` via `fly machine exec` (expiry now+90s, refreshed every
  30s, removed on exit). The watcher treats a live pin as busy. `--dry-run`
  prints the `fly machine exec` equivalents and writes nothing.
- **Cost / metrics:** `vibectl sessions` shows a per-session `cost` column;
  `vibectl metrics` reads `/data/state/metrics.jsonl` via `fly machine exec`
  and prints each past VM run (start/stop, reason, total `llm_cost_usd`,
  per-session costs). `--dry-run` prints the fly equivalents.

## Dev

```bash
uv run pytest                 # from this directory (tests/; dev group supplies pytest)
```
