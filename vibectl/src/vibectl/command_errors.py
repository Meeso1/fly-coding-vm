"""Per-command friendly error messages, looked up by precondition or kind.

Wired into ``vibectl`` via :func:`vibectl.ui.command_error`: a failure is
rendered as::

    message_for(command, key)   # key: Precondition | ErrorKind

which implements EXACTLY::

    PER_COMMAND.get(command, {}).get(key) or DEFAULT.get(key) or generic

i.e. common texts live in :data:`DEFAULT`, but the LOOKUP IS ALWAYS PER
COMMAND: a command may override any key with its own wording.
"""

from __future__ import annotations

from vibectl.preconditions import Precondition
from vibectl.result import ErrorKind

# Common (per-key) messages; a command-specific entry always wins.
DEFAULT: dict[Precondition | ErrorKind, str] = {
    Precondition.APP_CONFIGURED: (
        "FLY_APP is not set — source the env file written by `vibectl init` "
        "(e.g. `source <app>.env`) and rerun"
    ),
    Precondition.FLY_INSTALLED: (
        "fly (flyctl) not found on PATH — install it "
        "(e.g. `brew install flyctl`) and run `fly auth login`"
    ),
    Precondition.FLY_AUTHENTICATED: "not authenticated with Fly.io — run `fly auth login`",
    Precondition.LOCAL_OPENCODE_CLI: (
        "`opencode` is not on PATH — install it (see opencode.ai/docs) "
        "or use `vibectl connect --web`"
    ),
    Precondition.PASSWORD_PRESENT: (
        "OPENCODE_PASSWORD is not set — recover it with `vibectl password`, "
        "then re-source the env file"
    ),
    Precondition.VM_EXISTS: (
        "no machine found for the app — create one with `vibectl deploy`"
    ),
    Precondition.VM_RUNNING: "the VM is not running — start it with `vibectl start`",
    Precondition.VM_REACHABLE: (
        "the VM is not reachable through the local proxy — "
        "start it with `vibectl connect`"
    ),
    ErrorKind.NOT_AUTHENTICATED: "not authenticated with Fly.io — run `fly auth login`",
    ErrorKind.APP_NOT_FOUND: (
        "the Fly app does not exist (or belongs to another org) — "
        "check FLY_APP or provision with `vibectl init <app>`"
    ),
    ErrorKind.MACHINE_NOT_FOUND: (
        "no machine found — recreate it with `vibectl deploy`"
    ),
    ErrorKind.MACHINE_STOPPED: "the VM is stopped — start it with `vibectl start`",
    ErrorKind.MACHINE_DEGRADED: (
        "the VM is up but unhealthy — check `vibectl status` / `vibectl logs`"
    ),
    ErrorKind.PROXY_UNAVAILABLE: (
        "the local fly proxy is unavailable — re-run this command "
        "(or `vibectl connect`)"
    ),
    ErrorKind.API_UNAUTHORIZED: (
        "the OpenCode API rejected the credentials — "
        "recover the password with `vibectl password`"
    ),
    ErrorKind.SESSION_NOT_FOUND: (
        "that OpenCode session does not exist — list them with `vibectl sessions`"
    ),
    ErrorKind.RATE_LIMITED: "rate limited — wait a moment and re-run the command",
    ErrorKind.SERVER_ERROR: (
        "the OpenCode server on the VM failed — check `vibectl status` / `vibectl logs`"
    ),
    ErrorKind.PERMISSION_DENIED: (
        "not allowed by Fly.io — run `fly auth login` and check your org membership"
    ),
    ErrorKind.BUILD_FAILED: (
        "the image build (or your Fly billing) failed — "
        "run `vibectl deploy` from a checkout and check Fly's billing page"
    ),
    ErrorKind.TRANSIENT: "a transient network/API problem — just retry the command",
    ErrorKind.NOT_INSTALLED: (
        "a required CLI is missing on PATH — install it and re-run"
    ),
    ErrorKind.BAD_INPUT: "invalid input or configuration — fix the flagged value and re-run",
    ErrorKind.INTERRUPTED: "interrupted (Ctrl-C) — re-run the command when ready",
    ErrorKind.UNKNOWN: (
        "an unexpected failure — re-run with --dry-run to inspect the exact command"
    ),
}

# Per-command overrides. The LOOKUP IS ALWAYS PER COMMAND: a command-specific
# entry beats DEFAULT; missing keys fall back per key (see message_for).
PER_COMMAND: dict[str, dict[object, str]] = {
    "init": {
        Precondition.FLY_INSTALLED: (
            "fly (flyctl) not found on PATH — `vibectl init` needs it to create the "
            "app, volume and secrets; install it (e.g. `brew install flyctl`) and "
            "run `fly auth login`"
        ),
        ErrorKind.APP_NOT_FOUND: (
            "Fly refused the app name — pick a fresh, globally unique name "
            "(init is NOT idempotent)"
        ),
        ErrorKind.BUILD_FAILED: (
            "the deploy after setup failed — the app/volume/secrets exist, so fix "
            "the build and re-run `vibectl deploy` (do NOT re-run init)"
        ),
    },
    "start": {
        Precondition.VM_EXISTS: (
            "`vibectl start` found no machine to start — create one with "
            "`vibectl deploy` (or check FLY_MACHINE_ID)"
        ),
        ErrorKind.MACHINE_NOT_FOUND: (
            "the machine to start does not exist — recreate it with "
            "`vibectl deploy`"
        ),
    },
    "stop": {
        Precondition.VM_EXISTS: (
            "`vibectl stop` found no machine to stop — create one with "
            "`vibectl deploy` (or check FLY_MACHINE_ID)"
        ),
        ErrorKind.MACHINE_NOT_FOUND: (
            "the machine to stop does not exist — nothing to do "
            "(check `vibectl status`)"
        ),
    },
    "status": {
        ErrorKind.APP_NOT_FOUND: (
            "the Fly app does not exist (or belongs to another org) — check "
            "FLY_APP or provision one with `vibectl init <app>`"
        ),
        ErrorKind.MACHINE_NOT_FOUND: (
            "the app has no machines — show one with `vibectl deploy`"
        ),
    },
    "config": {
        ErrorKind.APP_NOT_FOUND: (
            "`vibectl config` could not read the VM configuration — the Fly app "
            "does not exist (or belongs to another org); check FLY_APP"
        ),
        ErrorKind.MACHINE_NOT_FOUND: (
            "`vibectl config` needs an existing machine — create one with "
            "`vibectl deploy` first"
        ),
    },
    "events": {
        ErrorKind.APP_NOT_FOUND: (
            "`vibectl events` could not read the VM event log — the Fly app does "
            "not exist (or belongs to another org); check FLY_APP"
        ),
        ErrorKind.MACHINE_NOT_FOUND: (
            "`vibectl events` needs an existing machine — create one with "
            "`vibectl deploy` first"
        ),
    },
    "logs": {
        Precondition.VM_RUNNING: (
            "the watcher only runs while the VM is up — start it with "
            "`vibectl start`, then re-run `vibectl logs --watcher`"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "the VM is stopped, so there is no watcher to tail — start it with "
            "`vibectl start` (plain `vibectl logs` works while stopped)"
        ),
    },
    "exec": {
        Precondition.VM_RUNNING: (
            "the VM must be running to exec a command — start it with "
            "`vibectl start`, then re-run `vibectl exec ...`"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "`vibectl exec` needs a running VM — start it with `vibectl start`"
        ),
    },
    "password": {
        Precondition.VM_RUNNING: (
            "the VM must be running to recover the password — start it with "
            "`vibectl start`, then re-run `vibectl password`"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "the password lives on the VM's /data volume — start the VM with "
            "`vibectl start` before recovering it"
        ),
    },
    "connect": {
        Precondition.VM_RUNNING: (
            "the VM must be running before `vibectl connect` can attach — "
            "start it with `vibectl start`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl connect` needs OPENCODE_PASSWORD to authenticate — recover "
            "it with `vibectl password` and re-source the env file"
        ),
        Precondition.LOCAL_OPENCODE_CLI: (
            "`vibectl connect` runs the local opencode TUI — install it (see "
            "opencode.ai/docs) or use `vibectl connect --web`"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "nothing to connect to — the VM is stopped; start it with "
            "`vibectl start` first"
        ),
    },
    "proxy": {
        Precondition.VM_RUNNING: (
            "the proxy forwards to a running VM — start it with `vibectl start` "
            "before `vibectl proxy`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl proxy` needs OPENCODE_PASSWORD for the client — recover it "
            "with `vibectl password` and re-source the env file"
        ),
        ErrorKind.PROXY_UNAVAILABLE: (
            "the local proxy could not be opened — is another `vibectl connect` "
            "holding the port? Try OC_PORT=<port>"
        ),
    },
    "prompt": {
        Precondition.VM_RUNNING: (
            "the VM must be running to send a prompt — start it with "
            "`vibectl start`, then re-run `vibectl prompt ...`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl prompt` needs OPENCODE_PASSWORD to talk to the OpenCode "
            "API — recover it with `vibectl password` and re-source the env file"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "prompts go through the VM's OpenCode server — start the VM with "
            "`vibectl start` first"
        ),
    },
    "sessions": {
        Precondition.VM_RUNNING: (
            "sessions are served by the VM's OpenCode server — start it with "
            "`vibectl start`, then re-run `vibectl sessions`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl sessions` needs OPENCODE_PASSWORD — recover it with "
            "`vibectl password` and re-source the env file"
        ),
        ErrorKind.API_UNAUTHORIZED: (
            "the OpenCode API rejected the credentials — recover the password "
            "with `vibectl password`, re-source the env file and retry"
        ),
    },
    "messages": {
        Precondition.VM_RUNNING: (
            "a session's messages are served by the VM's OpenCode server — start "
            "it with `vibectl start`, then re-run `vibectl messages <sid>`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl messages` needs OPENCODE_PASSWORD — recover it with "
            "`vibectl password` and re-source the env file"
        ),
        ErrorKind.SESSION_NOT_FOUND: (
            "that OpenCode session does not exist (it may have been deleted) — "
            "list the current ones with `vibectl sessions`"
        ),
    },
    "metrics": {
        Precondition.VM_RUNNING: (
            "metrics are recorded in the VM's state DB on its /data volume — start it "
            "with `vibectl start`, then re-run `vibectl metrics`"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "`vibectl metrics` reads the state DB on the VM's /data volume — "
            "start the VM first"
        ),
    },
    "failures": {
        Precondition.VM_RUNNING: (
            "failure notes live in the VM's state DB on its /data volume — start it "
            "with `vibectl start`, then re-run `vibectl failures`"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl failures` needs OPENCODE_PASSWORD — recover it with "
            "`vibectl password` and re-source the env file"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "`vibectl failures` reads the state DB on the VM — start the VM with "
            "`vibectl start` first"
        ),
    },
    "work": {
        Precondition.VM_RUNNING: (
            "`vibectl work` delegates to `vm-tools start-work` on the VM — start it "
            "with `vibectl start` (it is NEVER auto-started)"
        ),
        Precondition.PASSWORD_PRESENT: (
            "`vibectl work` needs OPENCODE_PASSWORD — recover it with "
            "`vibectl password` and re-source the env file"
        ),
        ErrorKind.MACHINE_STOPPED: (
            "`vibectl work` needs a running VM (it is never auto-started) — start it "
            "with `vibectl start` and re-run the command"
        ),
    },
    "deploy": {
        Precondition.FLY_INSTALLED: (
            "fly (flyctl) not found on PATH — `vibectl deploy` needs it to build "
            "and release the image; install it and run `fly auth login`"
        ),
        ErrorKind.BUILD_FAILED: (
            "the image build failed (or Fly billing did) — run `vibectl deploy` "
            "from a checkout of the repo and check Fly's billing page"
        ),
    },
}


def message_for(command: str, key: Precondition | ErrorKind) -> str:
    """The user-facing message for ``key`` when ``command`` failed.

    Per-command override beats DEFAULT beats the generic fallback — the
    LOOKUP IS ALWAYS PER COMMAND.
    """
    generic = f"the command failed ({getattr(key, 'value', str(key))})"
    return (
        PER_COMMAND.get(command, {}).get(key)
        or DEFAULT.get(key)
        or generic
    )


__all__ = ["DEFAULT", "PER_COMMAND", "message_for"]