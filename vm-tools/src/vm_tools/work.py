"""``vm-tools start-work``: register a work item and delegate it to a worker session.

The whole flow (plan §7) runs on the VM, in eight phases, and prints exactly
one JSON line without waiting on the worker:

1. generate the work item ID (UUIDv4) first and store the prompt in the shared
   state DB (``work_items``, status ``pending``);
2. pre-session gate: a repo-scoped GitHub App token, the checkout in
   ``$VM_WORK_DIR/<repo>`` with its credential helper, and ``git ls-remote`` —
   any failure aborts before a session exists;
3. create the worker session rooted at the checkout (``POST /api/session``);
4. pin its coordinator model at creation (never the server default);
5. permission pre-flight for ``git commit`` / ``git push`` (``allow`` required);
6. the ``worker-no-delegate`` instruction and the wrapped prompt — the command
   owns all scaffolding, the caller supplies only the task text;
7. one ~15 s health check, then the explicit ``worker`` (and ``starter``) links;
8. the JSON report.

Fire-and-forget: no polling, no retry of the flow, no fix attempts, and no
"continue an existing work item" path (a follow-up is a new work item). The
session is deleted only when it was created but no prompt was forwarded.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
from shared import SqliteStore, StateStore

from .github_app import get_or_mint_token, mint_token_with_expiry

OPENCODE_URL = "http://127.0.0.1:4096"
DEFAULT_MODEL = "openrouter/tencent/hy4"
#: One comma-separated value: split on ',', stripped, order preserved (no validation).
DEFAULT_CODING_MODELS = "openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512"
PROVIDER_ID = "openrouter"
DEFAULT_BRANCH = "main"
RUNNING = "running"
PENDING = "pending"

#: The single health check (seconds); injectable so tests do not wait.
HEALTH_CHECK_SECONDS = 15.0
#: Permission checks: a few attempts absorb the session's config-load race.
PERMISSION_ATTEMPTS = 3
PERMISSION_RETRY_SECONDS = 1.0

TOKEN_ENV = "GITHUB_TOKEN"
STARTER_ENV = "OPENCODE_SESSION_ID"
SOURCE_SESSION = "session"
SOURCE_CLI = "cli"
WORKER_ROLE = "worker"
STARTER_ROLE = "starter"

SUMMARIES_DIR = "/data/summaries"
NO_DELEGATE_ENTRY = "worker-no-delegate"

SESSION_PATH = "/api/session"
PERMISSION_PATH = "/api/session/{sid}/permission"
PROMPT_PATH = "/api/session/{sid}/prompt"
MESSAGES_PATH = "/api/session/{sid}/message"
INSTRUCTION_PATH = "/api/experimental/session/{sid}/instructions/entries/{entry}"

CREDENTIAL_HELPER = (
    '!f() { echo "username=x-access-token"; echo "password=$GITHUB_TOKEN"; }; f'
)

NO_DELEGATE_RULE = (
    "You are a WORKER (do-stuff) session rooted at {repo_dir}. Do ALL work here. "
    "NEVER use the start-repo-work skill — it is only for the global /root session "
    "to spawn workers. If you are not in /root, you are a worker: refuse to delegate "
    "and just do the task."
)

#: The wrapped worker prompt. ``{{SID}}`` is replaced with the new worker's session
#: ID by the command; every other ``{{TOKEN}}`` is filled by ``build_wrapped_prompt``.
PROMPT_TEMPLATE = """WORKER (do-stuff) session rooted at {{REPO_DIR}}: do ALL the work here, in this session. NEVER use the start-repo-work skill again in this session (it exists only for the global /root session to spawn workers). If you are not in /root, you are a worker: refuse to delegate and just do the task.

WORK ITEM: this task is work item {{WORK_ITEM_ID}} (repo {{REPO}}{{BRANCH_NOTE}}). The ID is fixed for this task: never start a "continuation" work item — a follow-up task is a new work item started by the caller.

GIT: commit and push before finishing — the rootfs is wiped when the VM stops, so unpushed work is lost. Never clone into /data. Before git or gh operations run `export GITHUB_TOKEN="$({{TOKEN_COMMAND}})"`; if git or gh fails with 401 the token has expired: run that command again to refresh it and retry.

MODELS: this session's model ({{MODEL}}) is the coordinator — use it for orchestration and planning only, never for writing code. {{CODING_MODELS}} Never use any other model and never rely on the server default model.

SUMMARY: when finished, `mkdir -p {{SUMMARIES_DIR}}` and write a SHORT high-level summary (non-obvious decisions and gotchas, not a list of code changes) to {{SUMMARIES_DIR}}/{{SID}}.md ({{SUMMARIES_DIR}} persists across VM stop/start), then store it with `vm-tools state put-summary --sid {{SID}} --file {{SUMMARIES_DIR}}/{{SID}}.md`.

COMPLETION RULE — set `succeeded` ONLY when the task is actually complete; a healthy session is not success. When the task is complete, run exactly:
vm-tools state set-status --work-item {{WORK_ITEM_ID}} --status succeeded
If the task cannot be completed (e.g. no network access, a required fetch fails, a tool is unavailable), do NOT set the marker; instead write a short free-text failure note via
vm-tools state add-failure --work-item {{WORK_ITEM_ID}} --text "..."
and finish. Never set `failed` yourself: it is derived from the absence of the marker.

TASK:
{{TASK}}"""


class WorkError(Exception):
    """A failed phase; its message becomes the brief JSON error of the report."""


class PermissionDenied(WorkError):
    """The repo's OpenCode config does not allow the worker to commit and push."""

    def __init__(self, repo: str, effects: dict[str, str]) -> None:
        self.repo = repo
        self.effects = effects
        blocked = "; ".join(
            f"`{cmd}` (effect {effect})" for cmd, effect in effects.items() if effect != "allow"
        )
        super().__init__(
            f"repo {repo}'s OpenCode config does not allow the worker to run {blocked}; "
            "no worker session was started"
        )


@dataclass(frozen=True)
class WorkResult:
    """The one-line JSON report of ``start-work`` (plan §7 phase 8)."""

    ok: bool
    work_item_id: str | None
    error: str | None = None
    worker_sid: str | None = None
    state: str | None = None
    model: str | None = None
    coding_models: tuple[str, ...] = ()

    @classmethod
    def failure(cls, work_item_id: str | None, error: str) -> WorkResult:
        """``{"ok": false, "error": ..., "work_item_id": ...}``; exit non-zero."""
        return cls(ok=False, work_item_id=work_item_id, error=error)

    @classmethod
    def running(
        cls,
        work_item_id: str,
        worker_sid: str,
        model: str,
        coding_models: Sequence[str],
    ) -> WorkResult:
        """``{"ok": true, ..., "state": "running", ...}``; exit 0."""
        return cls(
            ok=True,
            work_item_id=work_item_id,
            worker_sid=worker_sid,
            state=RUNNING,
            model=model,
            coding_models=tuple(coding_models),
        )

    def to_json(self) -> dict:
        """Exactly the documented report shape."""
        if not self.ok:
            return {"ok": False, "error": self.error, "work_item_id": self.work_item_id}
        return {
            "ok": True,
            "work_item_id": self.work_item_id,
            "worker_sid": self.worker_sid,
            "state": self.state,
            "model": self.model,
            "coding_models": list(self.coding_models),
        }


@dataclass(frozen=True)
class HealthResult:
    """Outcome of the single health check."""

    ok: bool
    error: str | None = None


# --- small pure helpers -----------------------------------------------------


def brief(exc: BaseException) -> str:
    """A one-line error message: never multi-line, never empty."""
    if isinstance(exc, KeyError) and exc.args:
        text = str(exc.args[0])
    else:
        text = str(exc) or exc.__class__.__name__
    return " ".join(text.split())


def describe(exc: BaseException) -> str:
    """``brief()``; unexpected exception types also name their class."""
    if isinstance(exc, WorkError):
        return brief(exc)
    return f"{exc.__class__.__name__}: {brief(exc)}"


def parse_coding_models(refs: str) -> list[str]:
    """Split the comma-separated ordered fallback list (strip, drop blanks, keep order)."""
    return [ref.strip() for ref in refs.split(",") if ref.strip()]


def coding_models_instruction(refs: Sequence[str]) -> str:
    """The ordered coding-model fallback instruction built from ``--coding-model``.

    ``first`` is the coding model; every further ref is a fallback tried on
    unavailability, 429s or repeated errors, in the given order.
    """
    first, rest = refs[0], list(refs[1:])
    if not rest:
        return (
            f"For coding subagents use `{first}`; no fallback is configured, so if it is "
            "unavailable write a failure note instead of switching models."
        )
    if len(rest) == 1:
        return (
            f"For coding subagents use `{first}`; on unavailability / 429 / repeated "
            f"errors fall through to `{rest[0]}`."
        )
    chain = ", then ".join(f"`{ref}`" for ref in rest)
    return (
        f"For coding subagents use `{first}`; on unavailability / 429 / repeated "
        f"errors fall through to {chain}, in that order."
    )


def pin_model_payload(ref: str) -> dict:
    """The known-good model pin: a bare ``modelID`` under ``providerID`` openrouter.

    Exactly one leading ``openrouter/`` is stripped from ``ref`` (the ref form is
    ``openrouter/<modelID>``), so refs are never doubled and a bare id passes as is.
    """
    model_id = ref.strip()
    prefix = f"{PROVIDER_ID}/"
    if model_id.startswith(prefix):
        model_id = model_id[len(prefix) :]
    return {"model": {"id": model_id, "providerID": PROVIDER_ID}}


def session_create_payload(repo: str, repo_dir: Path, model_ref: str) -> dict:
    """``POST /api/session`` body: repo-rooted worker titled ``<repo> (worker)``, model pinned."""
    return {
        "location": {"directory": str(repo_dir)},
        "title": f"{repo} (worker)",
        **pin_model_payload(model_ref),
    }


def permission_commands(branch: str) -> list[str]:
    """The shell commands the worker must be allowed to run."""
    return ["git commit -m wip", f"git push -u origin {branch}"]


def summary_path(sid: str) -> str:
    """Where the worker writes its task summary (``/data`` survives VM stops)."""
    return f"{SUMMARIES_DIR}/{sid}.md"


def _fill(template: str, **values: str) -> str:
    """Replace ``{{KEY}}`` tokens; ``{{TASK}}`` last so task text is never expanded."""
    out = template
    for key, value in values.items():
        if key != "TASK":
            out = out.replace("{{" + key + "}}", value)
    return out.replace("{{TASK}}", values.get("TASK", ""))


def build_wrapped_prompt(
    task: str,
    *,
    sid: str,
    work_item_id: str,
    repo: str,
    repo_dir: Path,
    branch: str | None,
    model: str,
    coding_models: Sequence[str],
) -> str:
    """The task text wrapped in the scaffolding the command owns (plan §7 phase 6).

    ``{{SID}}`` is substituted with the worker's session ID. The prompt names
    the work item, the ordered coding-model fallbacks, the two ``vm-tools
    state`` commands and the completion rule; the caller's LLM supplies only
    ``task``.
    """
    return _fill(
        PROMPT_TEMPLATE,
        WORK_ITEM_ID=work_item_id,
        REPO=repo,
        BRANCH_NOTE=f", branch {branch}" if branch else "",
        REPO_DIR=str(repo_dir),
        TOKEN_COMMAND=f"vm-tools token {repo}",
        MODEL=model,
        CODING_MODELS=coding_models_instruction(coding_models),
        SUMMARIES_DIR=SUMMARIES_DIR,
        SID=sid,
        TASK=task,
    )


def starter_from_env(environ: dict | None = None) -> str | None:
    """The calling global session (``OPENCODE_SESSION_ID``), for the interactive flow only."""
    env = os.environ if environ is None else environ
    return env.get(STARTER_ENV, "").strip() or None


# --- OpenCode API helpers ---------------------------------------------------


def oc_client(
    store: StateStore,
    *,
    base_url: str = OPENCODE_URL,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """An ``httpx`` client for the local OpenCode API with basic auth from the state DB."""
    password = store.get_state("opencode_password")
    if not password:
        raise WorkError("opencode_password is not set in the state DB")
    return httpx.Client(
        base_url=base_url, auth=("opencode", password), timeout=30, transport=transport
    )


def _request(client: httpx.Client, method: str, path: str, **kwargs) -> httpx.Response:
    """One API call; transport and HTTP errors become brief ``WorkError``s."""
    try:
        response = client.request(method, path, **kwargs)
        response.raise_for_status()
        return response
    except httpx.HTTPStatusError as exc:
        snippet = " ".join(exc.response.text.split())[:200]
        raise WorkError(f"{method} {path}: HTTP {exc.response.status_code} {snippet}".rstrip()) from exc
    except httpx.HTTPError as exc:
        raise WorkError(f"{method} {path}: {brief(exc)}") from exc


def _unwrap(response: httpx.Response) -> object:
    """OpenCode replies are the object itself or wrapped in ``{"data": ...}``."""
    body = response.json()
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def create_session(client: httpx.Client, repo: str, repo_dir: Path, model_ref: str) -> str:
    """Create the worker session (model pinned at creation) and return ``.data.id``."""
    response = _request(client, "POST", SESSION_PATH, json=session_create_payload(repo, repo_dir, model_ref))
    data = _unwrap(response)
    sid = data.get("id") if isinstance(data, dict) else None
    if not sid:
        raise WorkError(f"POST {SESSION_PATH}: response has no session id")
    return str(sid)


def delete_session(client: httpx.Client, sid: str) -> None:
    """Best-effort ``DELETE`` of a session that never received a prompt."""
    try:
        _request(client, "DELETE", f"{SESSION_PATH}/{sid}")
    except WorkError as exc:
        print(f"start-work: could not delete session {sid}: {exc}", file=sys.stderr)


def ask_permission(client: httpx.Client, sid: str, command: str) -> str:
    """The effective permission (``allow``/``ask``/``deny``) for one shell command."""
    response = _request(
        client, "POST", PERMISSION_PATH.format(sid=sid), json={"action": "shell", "resources": [command]}
    )
    data = _unwrap(response)
    effect = data.get("effect") if isinstance(data, dict) else None
    return str(effect or "").lower()


def permission_preflight(
    client: httpx.Client,
    sid: str,
    branch: str,
    *,
    repo: str = "",
    attempts: int = PERMISSION_ATTEMPTS,
    retry_seconds: float = PERMISSION_RETRY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    """Evaluate commit and push permissions; return their effects once all ``allow``.

    A fresh session may not have loaded its config yet, so the check is retried
    up to ``attempts`` times. ``PermissionDenied`` carries the last effects.
    """
    effects: dict[str, str] = {}
    for attempt in range(attempts):
        effects = {cmd: ask_permission(client, sid, cmd) for cmd in permission_commands(branch)}
        if all(effect == "allow" for effect in effects.values()):
            return effects
        if attempt + 1 < attempts:
            sleep(retry_seconds)
    raise PermissionDenied(repo, effects)


def put_no_delegate_rule(client: httpx.Client, sid: str, repo_dir: Path) -> None:
    """Attach the per-session instruction entry that forbids delegation from a worker."""
    _request(
        client,
        "PUT",
        INSTRUCTION_PATH.format(sid=sid, entry=NO_DELEGATE_ENTRY),
        json={"value": NO_DELEGATE_RULE.format(repo_dir=repo_dir)},
    )


def post_prompt(client: httpx.Client, sid: str, text: str) -> None:
    """Forward ``text`` to the session (returns once queued, not when the agent finishes)."""
    _request(client, "POST", PROMPT_PATH.format(sid=sid), json={"text": text})


def _error_text(value: object) -> str:
    """A brief description of an ``error`` value (plain string or structured object)."""
    if isinstance(value, dict):
        data = value.get("data")
        detail = data.get("message") if isinstance(data, dict) else None
        value = detail or value.get("message") or value.get("name") or value
    return brief(str(value))


def assess_health(messages: object, session: object) -> HealthResult:
    """Unhealthy when the newest message carries an error or the session failed."""
    newest = messages[0] if isinstance(messages, list) and messages else None
    if isinstance(newest, dict) and newest.get("error"):
        return HealthResult(False, f"worker session errored: {_error_text(newest['error'])}")
    if isinstance(session, dict) and (session.get("outcome") == "failed" or session.get("error")):
        reason = session.get("error") or f"outcome {session.get('outcome')}"
        return HealthResult(False, f"worker session failed: {_error_text(reason)}")
    return HealthResult(True)


def check_health(
    client: httpx.Client,
    sid: str,
    *,
    wait: float = HEALTH_CHECK_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> HealthResult:
    """The one health check: sleep ``wait`` seconds, then inspect the newest message and session."""
    sleep(wait)
    try:
        messages = _unwrap(_request(client, "GET", MESSAGES_PATH.format(sid=sid)))
        session = _unwrap(_request(client, "GET", f"{SESSION_PATH}/{sid}"))
    except WorkError as exc:
        return HealthResult(False, f"health check failed: {exc}")
    return assess_health(messages, session)


# --- repo gate --------------------------------------------------------------


def _git(*args: str, cwd: Path | None = None, check: bool = True) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=check)


def default_branch(dest: Path) -> str:
    """The checkout's default branch (``origin/HEAD``), or ``main`` when unknown."""
    result = subprocess.run(
        ["git", "-C", str(dest), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    name = result.stdout.strip().removeprefix("origin/")
    return name if result.returncode == 0 and name else DEFAULT_BRANCH


def resolve_branch(dest: Path, branch: str | None) -> str:
    """The branch the worker pushes to: the requested one, else the checkout's default."""
    return branch or default_branch(dest)


def ensure_repo(repo: str, branch: str | None, *, token: str, work_dir: Path | None = None) -> Path:
    """Clone (or update) owner/repo into <work_dir>/<repo> and return the checkout path.

    The token authenticates the initial clone (then it is stripped from the
    remote URL); a credential helper reading $GITHUB_TOKEN is set in the repo's
    local git config.
    """
    work_dir = work_dir or Path(os.environ.get("VM_WORK_DIR", "/root/work"))
    work_dir.mkdir(parents=True, exist_ok=True)
    name = repo.split("/")[-1]
    dest = work_dir / name

    if (dest / ".git").exists():
        _git("-C", str(dest), "fetch", "origin", "--prune")
    else:
        _git("clone", f"https://x-access-token:{token}@github.com/{repo}.git", str(dest))
        # never leave the token in the stored remote URL
        _git("-C", str(dest), "remote", "set-url", "origin", f"https://github.com/{repo}.git")

    _git("-C", str(dest), "config", "credential.helper", CREDENTIAL_HELPER)
    if branch:
        _git("-C", str(dest), "checkout", branch)
    _git("-C", str(dest), "pull", "--ff-only", check=False)
    return dest


def prepare_repo(
    repo: str,
    branch: str | None,
    *,
    store: StateStore,
    work_dir: Path | None = None,
) -> Path:
    """Phase 2: token, checkout, credential helper and the ``git ls-remote`` auth check."""
    token = get_or_mint_token(repo, store=store)
    os.environ[TOKEN_ENV] = token  # for the credential helper of subsequent git calls
    dest = ensure_repo(repo, branch, token=token, work_dir=work_dir)
    try:
        _git("-C", str(dest), "ls-remote", "origin", "HEAD")
    except subprocess.CalledProcessError as exc:
        raise WorkError(f"git ls-remote origin HEAD failed (exit {exc.returncode})") from exc
    return dest


# --- the orchestration ------------------------------------------------------


def read_prompt(prompt_file: str | None, task: str | None) -> str:
    """The task text: read from ``--prompt-file`` or taken from ``--task`` (exactly one)."""
    if (prompt_file is None) == (task is None):
        raise WorkError("exactly one of --prompt-file or --task is required")
    if task is not None:
        return task
    try:
        return Path(prompt_file).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:  # ValueError: undecodable file
        raise WorkError(f"cannot read prompt file: {brief(exc)}") from exc


def register_work_item(
    store: StateStore, prompt: str, repo: str, branch: str | None, starter_sid: str | None
) -> str:
    """Phase 1: generate the work item ID first, then store the prompt (status ``pending``)."""
    work_item_id = str(uuid.uuid4())
    source = SOURCE_SESSION if starter_sid else SOURCE_CLI
    store.create_work_item(work_item_id, prompt, repo, branch, source, starter_sid)
    return work_item_id


def link_sessions(store: StateStore, work_item_id: str, worker_sid: str, starter_sid: str | None) -> None:
    """Write the explicit ``worker`` link and, in the interactive flow, the ``starter`` link."""
    store.link_session(work_item_id, worker_sid, WORKER_ROLE)
    if starter_sid:
        store.link_session(work_item_id, starter_sid, STARTER_ROLE)


def start_work(
    repo: str,
    branch: str | None = None,
    *,
    prompt_file: str | None = None,
    task: str | None = None,
    model: str = DEFAULT_MODEL,
    coding_model: str = DEFAULT_CODING_MODELS,
    starter_sid: str | None = None,
    store: StateStore | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    health_wait: float | None = None,
    sleep: Callable[[float], None] | None = None,
) -> WorkResult:
    """Run the eight phases and return the report printed by the CLI.

    ``starter_sid`` defaults to ``OPENCODE_SESSION_ID``: set for the
    interactive flow (``source=session``, starter linked), absent for the
    direct CLI flow (``source=cli``, no starter). ``client`` (an ``httpx``
    client with the API auth) and ``work_dir`` are injectable, as are the
    health-check ``health_wait`` (seconds; default ~15) and ``sleep`` (both
    resolved at call time, so tests never really wait).
    """
    sleep = time.sleep if sleep is None else sleep
    health_wait = HEALTH_CHECK_SECONDS if health_wait is None else health_wait
    try:
        coding_models = parse_coding_models(coding_model)
        if not coding_models:
            raise WorkError("--coding-model must name at least one model")
        prompt = read_prompt(prompt_file, task)
    except WorkError as exc:
        return WorkResult.failure(None, brief(exc))

    store = store or SqliteStore()
    starter_sid = starter_sid or starter_from_env()
    try:
        work_item_id = register_work_item(store, prompt, repo, branch, starter_sid)
    except Exception as exc:
        return WorkResult.failure(None, describe(exc))

    sid: str | None = None
    prompt_posted = False
    own_client = client is None
    try:
        repo_dir = prepare_repo(repo, branch, store=store, work_dir=work_dir)
        if client is None:
            client = oc_client(store)
        sid = create_session(client, repo, repo_dir, model)
        permission_preflight(client, sid, resolve_branch(repo_dir, branch), repo=repo, sleep=sleep)
        put_no_delegate_rule(client, sid, repo_dir)
        post_prompt(
            client,
            sid,
            build_wrapped_prompt(
                prompt,
                sid=sid,
                work_item_id=work_item_id,
                repo=repo,
                repo_dir=repo_dir,
                branch=branch,
                model=model,
                coding_models=coding_models,
            ),
        )
        prompt_posted = True  # from here on the session is kept for inspection
        link_sessions(store, work_item_id, sid, starter_sid)
        health = check_health(client, sid, wait=health_wait, sleep=sleep)
    except Exception as exc:
        if sid is not None and not prompt_posted and client is not None:
            delete_session(client, sid)
        return WorkResult.failure(work_item_id, describe(exc))
    finally:
        if own_client and client is not None:
            client.close()

    if not health.ok:
        return WorkResult.failure(work_item_id, health.error or "worker session is unhealthy")
    return WorkResult.running(work_item_id, sid, model, coding_models)


def save_token(repo: str, token: str | None = None, *, store: StateStore | None = None) -> str:
    """Store a repo-scoped token in the state DB (``tokens`` table); mint one if absent.

    Returns a short human-readable confirmation (for stderr).
    """
    store = store or SqliteStore()
    if token is None:
        token, expires_at = mint_token_with_expiry(repo)
    else:
        expires_at = time.time() + 3600  # GitHub installation tokens live 1 h
    store.set_token(repo, token, expires_at)
    minutes = max(0, round((expires_at - time.time()) / 60))
    return f"token for {repo} stored in the state DB (expires in {minutes} min)"
