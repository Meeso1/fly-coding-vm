# Agent rules on this VM

## Sessions and locations
- The **global session** lives in `$HOME` (`/root`) — that is where prompts
  arrive. When a task is about a specific GitHub repo, use the
  **start-repo-work** skill: it runs `vm-tools start-work <owner/repo>
  --prompt-file ... --model ... --coding-model ...`, which clones the repo into
  `/root/work/<repo>`, mints a repo-scoped GitHub token, creates a dedicated
  worker session rooted at the repo (so the repo's own `AGENTS.md` and
  `.opencode/skills` apply), pins its model and hands it the task. Do the
  actual work in that repo-root session; the global session only delegates
  and lets go.
- Worker sessions live under `/root/work/<repo>` and never delegate: if your
  working directory is not `/root`, refuse to run `start-repo-work` and do
  the task yourself.
- VM-wide skills (`start-repo-work`, `gh-token`) are global:
  `~/.config/opencode/skills/`.

## Work items and the state DB
- Every delegated task is a **work item** with an ID (a UUID) generated on the
  VM by `vm-tools start-work`; its JSON reply carries `work_item_id` and the
  worker `sid`. One prompt = one work item; a follow-up is a new work item.
- All VM state lives in ONE SQLite DB on the volume,
  `/data/state/state.db`: the work items and their linked sessions, failure
  notes, per-run cost metrics, task summaries, the server password, the boot
  id and repo-scoped GitHub tokens. The ONLY way to read or write it is
  `vm-tools state <METHOD>` (one JSON line per call, `{"ok": ...}`; list the
  methods with `vm-tools state --help`). Never open the DB with sqlite
  yourself and never write loose files under `/data/state`.
- **Models:** `--model` is the coordinator/planning model pinned on the worker
  session (default `openrouter/tencent/hy4`); `--coding-model` is a
  comma-separated ordered fallback list for the coding subagents (default
  `openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512`). Pass both
  explicitly when delegating; coding must never silently fall back to the
  coordinator model or the server default.
- **Completion rule — the same rule for every work item you finish:**
  set `succeeded` only when the task is actually complete; otherwise write a
  short free-text failure note via `vm-tools state add-failure --work-item <id>
  --text "..."` and leave the marker unset.

  ```bash
  vm-tools state set-status --work-item <id> --status succeeded   # ONLY on real completion
  vm-tools state add-failure --work-item <id> --text "..."         # why it could not be completed
  ```

  A healthy session is not success: if the task cannot be completed (e.g. no
  network access, a required fetch fails, a tool is unavailable), do **not**
  set the marker. Without it a finished work item shows as `failed` — that is
  intended. `failed` is derived and never stored: `set-status` accepts only
  `succeeded`.

## Ephemeral machine
- The rootfs is wiped when the machine stops; only `/data` (volume) persists.
  Never clone repos into `/data`. Repos live in `/root/work` and are always
  pushed to GitHub before finishing — unpushed work is lost on stop.
- A watcher stops the VM automatically when no session is running and none was
  updated for 15 minutes (and after 12 h max uptime regardless). Do NOT stop
  the machine yourself; just finish, push, and summarize.

## Task summaries
- When a task is finished, write a SHORT high-level summary (2-5 lines:
  non-obvious decisions and gotchas, not a list of code changes) and store it
  in the state DB under your session ID (`/data` persists across VM
  stop/start):

  ```bash
  cat > /tmp/summary.md <<'EOF'
  <summary>
  EOF
  vm-tools state put-summary --sid "$OPENCODE_SESSION_ID" --file /tmp/summary.md
  ```

## GitHub auth
- Access is via repo-scoped GitHub App tokens (valid 1 h) stored in the state
  DB's `tokens` table, keyed by repo. `vm-tools start-work` mints one for its
  repo and tells the worker to `export GITHUB_TOKEN` from it; git in the repo
  uses a credential helper that reads `$GITHUB_TOKEN` from the environment.
  On a 401 (expired), refresh with the **gh-token** skill:
  `export GITHUB_TOKEN="$(vm-tools token <owner/repo>)"`.
