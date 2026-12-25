"""Diagnose low-level flyctl/API failures into friendly causes + fixes.

Pure module: no subprocess, no Rich. :func:`diagnose_command` maps raw
flyctl stderr/stdout (via a case-insensitive regex catalog) to a
:class:`Failure` (:data:`Diagnosis` is an alias for it) with a coarse
:class:`~vibectl.result.ErrorKind`, likely causes and actionable suggestions;
:func:`diagnose_api` does the same for OpenCode HTTP API failures.
Everything that goes into a Failure is passed through the caller's
``redact`` so no secret is ever included verbatim.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from dataclasses import replace

from .config import ConfigError
from .result import CommandError, ErrorKind, Failure  # noqa: F401  (re-export)

# Backwards-compatible alias: a Diagnosis *is* a Failure now.
Diagnosis = Failure


# --- the pattern catalog ------------------------------------------------------

CatalogEntry = tuple[re.Pattern[str], str, tuple[str, ...], tuple[str, ...], ErrorKind]


def _catalog() -> tuple[CatalogEntry, ...]:
    def entry(
        pattern: str,
        summary: str,
        causes: tuple[str, ...],
        suggestions: tuple[str, ...],
        kind: ErrorKind,
    ) -> CatalogEntry:
        return (re.compile(pattern, re.IGNORECASE), summary, causes, suggestions, kind)

    return (
        entry(
            r"not logged in|unauthorized|unauthenticated|authentication|"
            r"please run ['\"]?fly auth login|401",
            "Not authenticated with Fly.io",
            ("flyctl has no valid API token for this machine/org",),
            (
                "run `fly auth login` (or set a valid FLY_API_TOKEN)",
                "check that the token belongs to the right Fly organization",
            ),
            ErrorKind.NOT_AUTHENTICATED,
        ),
        entry(
            r"app not found|could not find app|no app named|app .* does not exist|404",
            "Fly app not found",
            (
                "FLY_APP points to an app that does not exist (or belongs to another org)",
                "the env file was never sourced, so FLY_APP fell back to a stale value",
            ),
            (
                "source the env file written by `vibectl init` (e.g. `source <app>.env`)",
                "list your apps with `fly apps list` and fix FLY_APP",
                "provision a new VM with `vibectl init <app>`",
            ),
            ErrorKind.APP_NOT_FOUND,
        ),
        entry(
            r"machine .* not found|machine not found|no machine|could not find machine",
            "Machine not found",
            (
                "FLY_MACHINE_ID is stale (the machine was destroyed or recreated)",
                "the app has no machines yet",
            ),
            (
                "unset FLY_MACHINE_ID to auto-resolve a live machine",
                "list machines with `fly machine list -a $FLY_APP --json`",
                "recreate the machine with `vibectl deploy`",
            ),
            ErrorKind.MACHINE_NOT_FOUND,
        ),
        entry(
            r"wireguard|tunnel|no route to host|dial tcp|i/o timeout|"
            r"connection refused|address already in use|bind:",
            "Private-network / local-port trouble",
            (
                "flyctl's WireGuard tunnel to your Fly org is missing or broken",
                "the local proxy port is taken or unreachable",
            ),
            (
                "run `fly doctor` to check the WireGuard setup",
                "recreate the tunnel with `fly wireguard create` / `fly wireguard reset`",
                "pick a free port with `OC_PORT=<port>` in the env file",
                "stop the other `vibectl connect` that may own the port",
            ),
            ErrorKind.PROXY_UNAVAILABLE,
        ),
        entry(
            r"region .* not found|invalid region|unknown region|volume.*already exists|"
            r"volume limit|no available|capacity",
            "Region / volume problem",
            (
                "FLY_REGION is not a valid Fly region for this machine/volume",
                "the volume already exists or the region has no capacity",
            ),
            (
                "check FLY_REGION in the env file against `fly platform regions`",
                "list volumes with `fly volumes list -a $FLY_APP`",
                "pick another region (`vibectl init <app> --region <code>`) or a smaller --volume-size",
            ),
            ErrorKind.BAD_INPUT,
        ),
        entry(
            r"permission denied|403|forbidden|not authorized",
            "Not allowed by Fly.io",
            (
                "the token/org membership does not allow this action on the app",
                "the token's scopes are too narrow",
            ),
            (
                "run `fly auth login` and retry",
                "check your organization membership and the token's scopes",
            ),
            ErrorKind.PERMISSION_DENIED,
        ),
        entry(
            r"docker|build failed|failed to build|Dockerfile|no space left|quota|billing|payment",
            "Build / billing problem",
            (
                "the image build failed (missing files, bad Dockerfile, or no space/quota)",
                "your Fly account has a billing/payment problem",
            ),
            (
                "run the deploy from a checkout of the repo (`vibectl deploy`)",
                "check the build output above and Fly's billing page",
            ),
            ErrorKind.BUILD_FAILED,
        ),
        entry(
            r"rate limit|429|too many requests",
            "Rate limited by Fly.io",
            ("too many API requests in a short window",),
            ("wait a moment and re-run the command",),
            ErrorKind.RATE_LIMITED,
        ),
        entry(
            r"EOF|context deadline exceeded|timed out|timeout",
            "Timed out talking to Fly.io",
            ("a transient network/API problem",),
            (
                "just retry the command",
                "check `fly status -a $FLY_APP`",
            ),
            ErrorKind.TRANSIENT,
        ),
        entry(
            r"command not found|no such file or directory",
            "Command missing on PATH",
            ("flyctl (or the remote command) is not installed where it was run",),
            (
                "install flyctl (e.g. `brew install flyctl`) and `fly auth login`",
            ),
            ErrorKind.NOT_INSTALLED,
        ),
    )


CATALOG = _catalog()


def _trim(text: str, max_lines: int = 30, max_chars: int = 2000) -> str:
    """Keep a sane amount of raw output, never empty when there is any."""
    if not text:
        return ""
    lines = text.rstrip("\n").splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"… [{len(lines) - max_lines} more lines]"]
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars] + f"… [{len(out) - max_chars} more chars]"
    return out


def diagnose_command(
    *,
    cmd: list[str],
    rc: int,
    stdout: str,
    stderr: str,
    app: str | None,
    redact: Callable[[str], str],
) -> Failure:
    """Turn a failed fly command into a friendly Failure.

    All matching catalog patterns are combined (deduped); unknown failures get
    a generic fallback. Everything is redacted via ``redact`` before use.
    """
    shown = redact(shlex.join(cmd))
    if rc == 130:
        return Failure(
            kind=ErrorKind.INTERRUPTED,
            title="Interrupted",
            summary=f"`{shown}` was interrupted (exit 130)",
            causes=("KeyboardInterrupt / Ctrl-C during the command",),
            suggestions=("re-run the command when ready",),
            raw=_trim(redact(stderr or stdout)),
            cmd=shown,
            rc=rc,
            app=app,
        )

    hay = redact(stderr or "")
    if not hay.strip():
        hay = redact(stdout or "")

    summaries: list[str] = []
    causes: list[str] = []
    suggestions: list[str] = []
    kind = ErrorKind.UNKNOWN  # the first matching catalog entry's kind
    for pattern, summary, cs, ss, entry_kind in CATALOG:
        if pattern.search(hay):
            if not summaries:
                kind = entry_kind
            if summary not in summaries:
                summaries.append(summary)
            for c in cs:
                if c not in causes:
                    causes.append(c)
            for s in ss:
                if s not in suggestions:
                    suggestions.append(s)

    if summaries:
        title = summaries[0] if len(summaries) == 1 else f"{summaries[0]} (+{len(summaries) - 1} more)"
        summary = f"`{shown}` failed with exit {rc}: {summaries[0]}" + (
            f" (also: {'; '.join(summaries[1:])})" if len(summaries) > 1 else ""
        )
    else:
        title = f"`{shown}` exited with code {rc}"
        summary = f"`{shown}` failed with exit code {rc}"
        causes = ["flyctl returned an error", "a network/auth/state problem"]
        suggestions = [
            "re-run with --dry-run to inspect the exact command",
            f"check logs/vibectl-{app}.log" if app else "check the vibectl activity log",
            "check `vibectl status` / `vibectl logs`",
        ]

    # make the env hint concrete when we know the app
    concrete = tuple(
        s.replace("<app>.env", f"{app}.env").replace("$FLY_APP", app)
        for s in suggestions
    )

    return Failure(
        kind=kind,
        title=title,
        summary=summary,
        causes=tuple(causes),
        suggestions=concrete,
        raw=_trim(hay),
        cmd=shown,
        rc=rc,
        app=app,
    )


def diagnose_api(
    *,
    method: str,
    path: str,
    url: str,
    status: int | None,
    detail: str,
    exc_reason: str | None,
    app: str | None,
    redact: Callable[[str], str],
) -> Failure:
    """Turn a failed OpenCode API call into a friendly Failure."""
    shown = f"{method} {path}"
    where = f"OpenCode API {shown} at {url}"
    detail = redact(detail or "")
    if status == 401 or status == 403:
        kind, title = (
            ErrorKind.API_UNAUTHORIZED, "OpenCode API rejected the credentials"
        )
        summary = f"{where} -> HTTP {status}"
        causes = ("OPENCODE_PASSWORD is missing or wrong",)
        suggestions = (
            "recover it with `vibectl password`, then re-source the env file",
            "check that OPENCODE_PASSWORD matches the VM's /data/state/opencode_password",
        )
    elif status == 404:
        kind, title = ErrorKind.SESSION_NOT_FOUND, "OpenCode session not found"
        summary = f"{where} -> HTTP 404"
        causes = (f"no session {path} exists (it may have been deleted)",)
        suggestions = ("list sessions with `vibectl sessions`",)
    elif status == 429:
        kind, title = ErrorKind.RATE_LIMITED, "OpenCode API rate limit"
        summary = f"{where} -> HTTP 429"
        causes = ("too many requests in a short window",)
        suggestions = ("wait a moment and retry",)
    elif status is not None and status >= 500:
        kind, title = ErrorKind.SERVER_ERROR, "OpenCode server error"
        summary = f"{where} -> HTTP {status}"
        causes = ("the OpenCode server on the VM failed",)
        suggestions = ("check `vibectl status` / `vibectl logs`",)
    elif "refused" in (exc_reason or "") or "unreachable" in (exc_reason or "") or exc_reason:
        kind, title = ErrorKind.PROXY_UNAVAILABLE, "OpenCode API unreachable"
        summary = f"{where} is unreachable ({exc_reason})"
        causes = (
            "the local `fly proxy` is not running (connection refused)",
            "the VM is stopped",
        )
        suggestions = (
            "start the proxy with `vibectl connect` (or re-run this command)",
            "start the VM with `vibectl start`",
            "check the password with `vibectl password`",
        )
    else:
        kind, title = ErrorKind.UNKNOWN, f"OpenCode API call failed ({shown})"
        summary = f"{where} failed"
        causes = ("unknown API failure",)
        suggestions = ("retry the command",)
    return Failure(
        kind=kind,
        title=title,
        summary=summary,
        causes=tuple(causes),
        suggestions=tuple(suggestions),
        raw=_trim(detail) or (_trim(redact(exc_reason or "")) if exc_reason else ""),
        cmd=shown,
        rc=status if status is not None else 2,
        app=app,
    )


def _brief_json_error(stdout: str) -> str | None:
    """The ``error`` of the last JSON line in ``stdout`` when it follows the
    vm-tools convention ``{"ok": false, "error": "<brief>"}``; else None."""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("ok") is False and obj.get("error"):
            return str(obj["error"])
    return None


def diagnose_remote_exec(
    *,
    cmd: list[str],
    rc: int,
    stdout: str,
    stderr: str,
    app: str | None,
    redact: Callable[[str], str],
) -> Failure:
    """Turn a remote command's non-zero exit into a friendly Failure.

    Used for exits observed through ``fly machine exec --json`` (plain
    ``machine exec`` hides them: flyctl itself exits 0). The remote command's
    OWN report wins: vm-tools commands print exactly one JSON line, and
    ``{"ok": false, "error": "<brief>"}`` becomes the summary so the user sees
    the real cause instead of "exit code 1". Both streams are kept (redacted)
    in ``raw`` because the useful line is usually on stdout.
    """
    shown = redact(shlex.join(cmd))
    out = redact(stdout or "")
    err = redact(stderr or "")
    brief = _brief_json_error(out)
    summary = brief or f"the command run on the VM exited with code {rc}"
    return Failure(
        kind=ErrorKind.UNKNOWN,
        title="Command failed on the VM",
        summary=summary,
        causes=(brief,) if brief else (f"the remote command exited with code {rc}",),
        suggestions=(
            "the detail line is the remote command's own error report",
            "inspect the VM with `vibectl logs --watcher` or `vibectl exec -- ...`",
        ),
        raw=_trim("\n".join(part for part in (out, err) if part)),
        cmd=shown,
        rc=rc,
        app=app,
    )


def classify(
    *,
    cmd: list[str],
    rc: int,
    stdout: str,
    stderr: str,
    app: str | None,
    redact: Callable[[str], str],
    log_path: str | None = None,
) -> Failure:
    """:func:`diagnose_command` plus a ``log_path`` for the persisted command log.

    The stdout/stderr passed here must already be safe to redact-or-emptied by
    the caller (pass ``""`` for sensitive commands whose output IS the secret).
    """
    failure = diagnose_command(
        cmd=cmd, rc=rc, stdout=stdout, stderr=stderr, app=app, redact=redact
    )
    if log_path:
        return replace(failure, log_path=log_path)
    return failure


__all__ = [
    "CATALOG",
    "CatalogEntry",
    "CommandError",
    "Diagnosis",
    "ErrorKind",
    "Failure",
    "classify",
    "diagnose_api",
    "diagnose_command",
    "diagnose_remote_exec",
]