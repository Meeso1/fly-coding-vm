---
name: start-repo-work
description: Start work on a GitHub repo — the GLOBAL /root session uses this to DELEGATE: clone into /root/work, spawn a dedicated WORKER session rooted at the repo, pre-flight-check that the repo's OpenCode permissions allow commit+push (otherwise delete the session again and report), forward the task WITH an explicit model policy, health-check the worker once (~15 s, catches instant failures like free-tier 429s), and return WITHOUT waiting. Use whenever a task concerns a specific repository; NEVER use it from a worker session.
---

This skill is the **delegation** mechanism, not the place where work happens.
Only the **global session** (in `$HOME` = `/root`) may use it. It spawns a
separate **worker** ("do-stuff") session rooted at the repo, hands the task to
it, and returns immediately.

## Who may run this skill (hard rule)

- **Only the global `/root` session.** Worker sessions live under
  `/root/work/<repo>` (their `location.directory` is NOT `/root`).
- If your current working directory / session directory is **not `/root`**
  (i.e. you are under `/root/work/...`), you are a WORKER session: **refuse to
  run this skill**. Do all the work in your own session instead. The skill
  exists only so the global session can spawn repo sessions; using it again
  from a worker would create pointless nested sessions.
- The worker session also carries a persistent instruction entry (step 4)
  forbidding `start-repo-work`; obey it.

## The global session: delegate, do NOT wait

1. Clone/update the repo and set up git auth (token stored for the worker):

   ```bash
   vm-tools start-work <owner/repo> [branch]
   ```

   Prints the repo path (e.g. `/root/work/<repo>`) and stores a repo-scoped
   GitHub App token in `/data/state/gh_token`.

2. Create a NEW **worker** session located at the repo root, marked in its
   title. `POST /api/session` returns `{"data":{...}}`, so read `.data.id`:

   ```bash
   SID=$(curl -sS -u "opencode:$OPENCODE_PASSWORD" -X POST \
     http://127.0.0.1:4096/api/session \
     -H 'Content-Type: application/json' \
     -d '{"location":{"directory":"/root/work/<repo>"},"title":"<repo> (worker)"}' \
     | jq -r '.data.id // .id')
   ```

   (Verified alternatives: `PATCH /api/session/$SID` with
   `{"title":"<repo> (worker)"}` refreshes the marker;
   `POST /api/session/$SID/model` sets the worker's model.)

3. **Pre-flight permission check — before anything is forwarded.** The worker
   must be able to commit and push: the rootfs (incl. `/root/work`) is wiped
   when the VM stops, so unpushed work is lost. Evaluate the repo's effective
   OpenCode permissions via `POST /api/session/$SID/permission` — the
   evaluation is bound to the session's location, so it must run on the
   just-created session rooted at the repo:

   ```bash
   check() {
     curl -sS -u "opencode:$OPENCODE_PASSWORD" -X POST \
       "http://127.0.0.1:4096/api/session/$SID/permission" \
       -H 'Content-Type: application/json' \
       -d "{\"action\":\"shell\",\"resources\":[\"$1\"]}" | jq -r '.data.effect'
   }
   check 'git commit -m "wip"'          # must be "allow"
   check 'git push -u origin <branch>'  # must be "allow"
   ```

   Both must return `allow`. Note: the VM ships `/root/work/.opencode/
   opencode.jsonc` (see Dockerfile) which already overrides any repo-level
   *direct* `opencode.jsonc` deny of shell `git push` (`.opencode` configs win
   over direct ones). What can still fail here is a repo-level `policies`
   hard-deny or a deny in the repo's own `.opencode/opencode.jsonc` — those
   outrank everything except managed preferences.

   If either check is NOT `allow` (`deny`, or `ask` — a headless session
   cannot answer an ask): **delete the session and do NOT forward the task**,
   then inform the user:

   ```bash
   curl -sS -u "opencode:$OPENCODE_PASSWORD" -X DELETE \
     "http://127.0.0.1:4096/api/session/$SID"
   ```

   Reply: repo `<repo>`'s OpenCode config does not allow the worker to run
   `<command>` (effect `<effect>`), so no worker session was started; the fix
   belongs to the repo's config (or commit/push from the global `/root`
   session, whose config allows shell).

4. Inject a persistent, per-session instruction entry forbidding delegation
   from the worker. It is attached to THAT session only — the global `/root`
   session's instructions stay unchanged:

   ```bash
   curl -sS -u "opencode:$OPENCODE_PASSWORD" -X PUT \
     "http://127.0.0.1:4096/api/experimental/session/$SID/instructions/entries/worker-no-delegate" \
     -H 'Content-Type: application/json' \
     -d '{"value":"You are a WORKER (do-stuff) session rooted at /root/work/<repo>. Do ALL work here. NEVER use the start-repo-work skill — it is only for the global /root session to spawn workers. If you are not in /root, you are a worker: refuse to delegate and just do the task."}'
   ```

   Verify (optional): `GET /api/experimental/session/$SID/instructions/entries`
   returns the `worker-no-delegate` entry; the global session's entries list is
   still `{"data":[]}`.

5. Forward the task to that session. The prompt itself **must** state three
   things: the worker role, the no-delegation rule (belt and braces with
   step 4), **and the model policy** (see "Default models" below, unless the
   task specifies its own models). A session created with `POST /api/session`
   gets NO model of its own and falls back to the server default — a
   free-tier model (`opencode/iceman-free`) that fails instantly with HTTP
   429 `provider.free-limit` once its usage limit is hit, producing zero
   tokens and zero work. Always pin the models in the prompt text:

   ```bash
   curl -sS -u "opencode:$OPENCODE_PASSWORD" -X POST \
     "http://127.0.0.1:4096/api/session/$SID/prompt" \
     -H 'Content-Type: application/json' \
     -d '{"text":"WORKER (do-stuff) session rooted at /root/work/<repo>: do ALL the work here. NEVER use the start-repo-work skill again in this session (it exists only for the global /root session to spawn workers). Commit and push before finishing. When finished, mkdir -p /data/summaries and write a SHORT high-level summary (non-obvious decisions/gotchas, not code changes) to /data/summaries/<session-id>.md. MODELS — use exactly these model strings (e.g. as the subagent `model` parameter): <model policy from the Default models section, or the task’s own model instructions if it has any>. TASK: <the task>"}'
   ```

6. **Health-check the worker once, right after creation.** A few seconds is
   enough to catch immediate failures (e.g. a 429 free-limit because the
   model was not pinned). Wait ~15 s, then inspect the session's newest
   message and its state:

   ```bash
   sleep 15
   curl -sS -u "opencode:$OPENCODE_PASSWORD" \
     "http://127.0.0.1:4096/api/session/$SID/message" | jq '.data[0]'
   curl -sS -u "opencode:$OPENCODE_PASSWORD" \
     "http://127.0.0.1:4096/api/session/$SID" | jq '{outcome, time}'
   ```

   If the newest assistant message carries an `error` (or the session
   `outcome` is `failed`), set a working model and re-send the prompt **once**:

   ```bash
   curl -sS -u "opencode:$OPENCODE_PASSWORD" -X POST \
     "http://127.0.0.1:4096/api/session/$SID/model" \
     -H 'Content-Type: application/json' \
     -d '{"providerID":"openrouter","modelID":"<a model from the policy>"}'
   # then re-POST the exact same prompt as in step 5
   ```

7. Reply to the user with the new session ID (`ses_...`) **and its state
   after the health check** (running / failed+retried), so it can be watched,
   then **continue your own work or disconnect immediately**.

   **Do NOT poll, wait for, or block on the worker session** — the single
   ~15 s health check in step 6 is the only waiting allowed. The global
   session delegates and lets go. Results can be read at any time by the user
   (or any later prompt) without the global session waiting:

   ```bash
   curl -sS -u "opencode:$OPENCODE_PASSWORD" \
     "http://127.0.0.1:4096/api/session/$SID/message" | jq '.data[]'
   ```

## Default models (when the task does not specify its own)

Always include this policy in the forwarded prompt (step 5) — pass the exact
`model` strings to the subagent tool:

- **Planning / repo exploration:** `openrouter/openrouter/tencent/hy4` (hy4).
  Spawn a planning subagent with this model; the worker session coordinates
  and does not write the code itself during planning.
- **Coding subagents, in order of preference:**
  1. `opencode/opencode/glm-5.3-flash-free` — the free GLM variant, the
     default for coding;
  2. `openrouter/openrouter/~z-ai/glm-latest` — "GLM latest", when the free
     variant is unavailable (e.g. 429 usage limits);
  3. `openrouter/openrouter/mistralai/devstral-2512` — Devstral 2, when GLM
     is not competent enough for a given subtask (repeated errors, unfinished
     work, stuck loops).

Never rely on the server default model (`opencode/iceman-free`): it is
free-tier and fails immediately once its usage limit is reached.

Rules:
- The forwarded prompt must always carry the model policy (step 5) — never
  spawn a worker that could silently fall back to the free-tier default.
- After the one health check in step 6, do not poll or wait for the worker.
- `OPENCODE_PASSWORD` is already in the environment.
- Never clone into `/data` (the volume); repos live in `/root/work` (rootfs).
- Always commit and **push** before finishing — the rootfs is wiped when the
  VM stops.
- On finishing, write a SHORT high-level summary (non-obvious decisions/gotchas,
  not code changes) to `/data/summaries/<session-id>.md` (`mkdir -p` first;
  `/data` persists across VM stop/start).
- If git/gh calls fail with 401, the token expired: use the `gh-token` skill.
- The watcher stops the VM only when no session is running anywhere and none
  was updated within the idle window, so "delegate and let go" is safe: the
  worker keeps the VM alive while it runs.
