---
name: start-repo-work
description: Delegate a task on a GitHub repo to a dedicated WORKER session — GLOBAL /root session only. Write the task to a prompt file, run `vm-tools start-work <owner/repo> [branch] --prompt-file ... --model ... --coding-model ...` (it clones the repo, mints a repo-scoped token, creates + model-pins the worker session, pre-flights commit/push permission, forwards the wrapped prompt and does ONE ~15 s health check), then reply with the work item ID + worker session ID + state and let go. Use whenever a task concerns a specific repository; NEVER use it from a worker session.
---

This skill is a **thin wrapper around one command**, `vm-tools start-work`.
It is the **delegation** mechanism, not the place where work happens: it hands
a task to a separate **worker** session rooted at the repo and returns without
waiting. Everything else — cloning, the GitHub token, session creation, the
model pin, the permission pre-flight, the wrapped worker prompt and the single
health check — is done by that command. Do **not** re-implement any of it with
`curl`/`jq` against the OpenCode API.

## Who may run this skill (hard rule)

- **Only the global `/root` session** (your session directory is `/root`).
- If your working directory is under `/root/work/...`, you are a **worker**
  session: **refuse to run this skill** and do the work yourself. Worker
  sessions also carry a persistent instruction entry forbidding delegation.

## Delegate in three steps

1. **Write the task text** to a prompt file. Put only the task in it (what to
   do, acceptance criteria, constraints) — the command adds the worker role,
   the git/push rules, the model policy and the completion rule itself, and
   stores the text as the work item's prompt in the VM state DB:

   ```bash
   cat > /tmp/task.md <<'EOF'
   <the task>
   EOF
   ```

   (For a short task, `--task "<the task>"` replaces the file.)

2. **Run the command**, passing both model parameters explicitly:

   ```bash
   vm-tools start-work <owner/repo> [branch] \
     --prompt-file /tmp/task.md \
     --model openrouter/tencent/hy4 \
     --coding-model openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512
   ```

   - `--model` is the **coordinator/planning model pinned on the worker
     session** (default `openrouter/tencent/hy4`). The worker coordinates with
     it and does not write code with it.
   - `--coding-model` is a **comma-separated, ordered fallback list** of
     coding models for the coding subagents the worker spawns (default
     `openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512`): the
     worker tries them in order and falls through to the next one on
     unavailability, HTTP 429 or repeated errors. Coding never silently uses
     the coordinator model or the server default. Unless the task names its
     own models, use these defaults.

   The command prints exactly ONE JSON line and exits 0 on success:

   ```json
   {"ok": true, "work_item_id": "<uuid4>", "worker_sid": "ses_...",
    "state": "running", "model": "openrouter/tencent/hy4",
    "coding_models": ["openrouter/~z-ai/glm-flash-latest", "openrouter/mistralai/devstral-2512"]}
   ```

   or `{"ok": false, "error": "<brief>", "work_item_id": ...}` with a non-zero
   exit. A failure is reported as is (the exact effect is in `error`): do not
   retry the flow, do not try to fix anything, do not delete the session.

3. **Reply and let go.** Tell the user the **work item ID**, the **worker
   session ID** and its **state**, then continue your own work or disconnect.
   Do **not** poll or wait for the worker. The user follows it from the local
   machine with `vibectl sessions --grouped` (status + cost per work item),
   `vibectl messages <sid>` and `vibectl failures`.

## Rules

- One prompt = one work item, with an ID generated on the VM by the command.
  There is no "continue work item X": a follow-up is a NEW work item whose
  prompt references the existing session.
- The worker keeps the VM alive while it runs (the idle watcher stops the
  machine only when no session is running anywhere), so "delegate and let go"
  is safe.
- Never clone into `/data` (the volume); repos live in `/root/work` (rootfs)
  and are pushed to GitHub before the worker finishes.
- If the command itself fails (non-zero exit), write a short free-text note
  so the reason is visible later:
  `vm-tools state add-failure --work-item <id> --text "<what the error said>"`.

## Completion rule (the same rule every work item follows)

A work item counts as **succeeded** only through an explicit marker, and the
marker is set by an agent — never by the command. If you ever finish a work
item yourself, apply exactly this rule: set `succeeded` only when the task is
actually complete; otherwise write a short free-text failure note via
`vm-tools state add-failure --work-item <id> --text "..."` and leave the marker
unset.

```bash
vm-tools state set-status --work-item <id> --status succeeded   # ONLY on real completion
vm-tools state add-failure --work-item <id> --text "..."         # why it could not be completed
```

A healthy session is not success: if the task cannot be completed (e.g. no
network access, a required fetch fails, a tool is unavailable), do **not**
set the marker. Without it, a finished work item shows as `failed` in
`vibectl sessions --grouped` — that is intended. `failed` is derived, never
stored: `set-status` accepts only `succeeded`.
