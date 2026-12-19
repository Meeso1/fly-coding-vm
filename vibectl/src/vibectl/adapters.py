"""Typed adapters over the fly/OpenCode/local primitives.

PHASE 1 FOUNDATION — DEFINED AND WIRED, NOT YET USED. Commands still call
:class:`vibectl.fly.Runner` (which raises :class:`CommandError`) today;
PHASE 2 will switch them over to these adapters, whose methods return
:class:`vibectl.result.Result` values instead of raising for *expected*
failures. Nothing in here prints or echoes anything: output rendering is the
caller's job (via the ``renderer=`` hook of :func:`vibectl.fly.invoke` and the
helpers in :mod:`vibectl.ui`).

Adapters reuse :class:`vibectl.log.ActivityLog` for redaction and
:class:`vibectl.commandlog.CommandLog` for the best-effort full-output
command log.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

from . import api, fly, ui
from .commandlog import CommandLog
from .config import ConfigError
from .errors import CommandError
from .errors import classify
from .log import ActivityLog
from .result import ErrorKind, Failure, Result


@dataclass(frozen=True)
class CommandOutput:
    """A successful command execution: everything that was captured."""

    stdout: str
    stderr: str
    rc: int
    shown: str  # redacted shlex-joined command line
    duration_s: float
    log_path: str | None = None  # persisted full-output command log, if any


class CommandAdapter:
    """Base: run one fly command and return a Result — never raise on rc!=0."""

    def __init__(
        self,
        log: ActivityLog,
        cmdlog: CommandLog | None = None,
        verbose: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.log = log
        self.cmdlog = cmdlog if cmdlog is not None else CommandLog(log=log)
        # Echo the raw (redacted) captured output in addition to persisting it.
        self.verbose = verbose
        # --dry-run: print the command instead of running it (no subprocess).
        self.dry_run = dry_run

    @property
    def _echo(self) -> bool:
        """True when the raw captured output should be echoed (``-v/--verbose``)."""
        return self.verbose or ui.verbose()

    def execute(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        label: str | None = None,
        live: bool = False,
        sensitive: bool = False,
        renderer=None,
    ) -> Result[CommandOutput]:
        """Run ``fly <argv>``, persist the full command log, classify failure.

        NO raw output is echoed by default: it is only persisted to the
        command log. ``renderer`` is the ONLY way output is shown while the
        command runs (a live run without an explicit renderer gets
        ``ui.stdout_renderer`` — never a raw passthrough); with ``-v/--verbose``
        the captured (redacted) output is echoed afterwards plus the
        command-log path. ``sensitive`` suppresses the persisted output
        entirely and keeps it out of the Failure and the echo.
        """
        cmd = ["fly", *argv]
        shown = shlex.join(cmd)
        if self.dry_run:
            redacted_shown = self.log.redact(shown)
            print(f"[dry-run] {redacted_shown}")
            self.log.write("fly", f"{shown} (dry-run)")
            return Result.Ok(
                CommandOutput(
                    stdout="", stderr="", rc=0, shown=redacted_shown,
                    duration_s=0.0, log_path=None,
                )
            )
        if live and renderer is None:
            renderer = ui.stdout_renderer  # never raw-passthrough a live stream
        res = fly.invoke(
            cmd,
            cwd=cwd,
            label=label,
            live=live,
            renderer=renderer,
            sensitive=sensitive,
            log=self.log,
        )
        # The exact activity-log line (tests assert this format).
        self.log.write("fly", f"{shown} -> exit {res.rc}")
        log_path = self.cmdlog.persist(
            cmd=cmd,
            shown=shown,
            cwd=cwd,
            rc=res.rc,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_s=res.duration_s,
            sensitive=sensitive,
        )
        if res.rc != 0:
            return Result.Fail(
                classify(
                    cmd=cmd,
                    rc=res.rc,
                    stdout="" if sensitive else res.stdout,
                    stderr="" if sensitive else res.stderr,
                    app=self.log.app,
                    redact=self.log.redact,
                    log_path=log_path,
                )
            )
        if self._echo and not sensitive:
            if not (live and renderer is not None):
                ui.command_output(
                    self.log.redact(res.stdout),
                    self.log.redact(res.stderr),
                    already_streamed=False,
                )
            # `ui.command_output` is already a no-op off the foreground thread;
            # guard this raw echo too so a background call (e.g. the connect-pin
            # refresher) can never print over a running TUI in `-v` mode.
            if log_path and ui.foreground():
                print(f"full output: {log_path}", file=sys.stderr)
        return Result.Ok(
            CommandOutput(
                stdout=res.stdout,
                stderr=res.stderr,
                rc=res.rc,
                shown=self.log.redact(res.shown),
                duration_s=res.duration_s,
                log_path=log_path,
            )
        )


def _image_str(image_ref: object) -> str:
    """``image_ref`` (a dict in real fly output) -> a readable string."""
    if isinstance(image_ref, dict):
        repo = image_ref.get("repository") or image_ref.get("registry") or ""
        tag = image_ref.get("tag") or image_ref.get("digest") or ""
        return f"{repo}:{tag}" if repo and tag else str(repo or tag or "")
    return str(image_ref) if image_ref else ""


@dataclass(frozen=True)
class MachineInfo:
    """One machine from ``fly machine list -a <app> --json`` (parsed fields +
    the raw dict). Field names follow fly's real output."""

    app: str
    id: str
    name: str
    state: str
    host_status: str
    cordoned: bool
    region: str
    image: str
    guest: dict
    mounts: list
    private_ip: str
    created_at: str
    updated_at: str
    events: list[dict]
    raw: dict


class FlyAdapter(CommandAdapter):
    """Typed, side-effect-free fly operations returning ``Result`` values."""

    def __init__(
        self, log: ActivityLog, cmdlog: CommandLog | None = None,
        verbose: bool = False, dry_run: bool = False,
    ) -> None:
        super().__init__(log, cmdlog, verbose, dry_run)
        # machine_info is memoized per app: PHASE 2's precondition checks must
        # not trigger N fly calls per command.
        self._machine_info_cache: dict[str, MachineInfo] = {}

    def clear_cache(self) -> None:
        """Drop the memoized machine info (call after start/stop/deploy...)."""
        self._machine_info_cache.clear()

    # --- read side ------------------------------------------------------------

    def machine_info(
        self, app: str, machine_id: str | None = None
    ) -> Result[MachineInfo]:
        """Parse ``fly machine list -a <app> --json`` into a MachineInfo.

        Prefers a live machine over a destroyed one (same logic as
        :func:`vibectl.fly.parse_machine_id`); with ``machine_id`` that exact
        machine is required. Empty list -> MACHINE_NOT_FOUND; app-not-found
        stderr -> APP_NOT_FOUND (via the catalog); bad JSON -> UNKNOWN.
        """
        cached = self._machine_info_cache.get(app)
        if cached is not None and (machine_id is None or cached.id == machine_id):
            return Result.Ok(cached)
        res = self.execute(
            ["machine", "list", "-a", app, "--json"], label="Resolving machine info"
        )
        if res.is_err:
            return Result.Fail(res.error_or_raise())  # e.g. APP_NOT_FOUND
        shown = res.value.shown if res.value else "fly machine list"
        rc = res.value.rc if res.value else 1
        out = res.value.stdout if res.value else ""
        try:
            machines = json.loads(out)
        except json.JSONDecodeError as exc:
            return Result.Fail(
                Failure(
                    kind=ErrorKind.UNKNOWN,
                    title="Could not parse `fly machine list --json`",
                    summary=f"could not parse `fly machine list --json`: {exc}",
                    causes=("flyctl printed something other than JSON",),
                    suggestions=(
                        "check `fly machine list -a $FLY_APP --json` output",
                        "re-run the command",
                    ),
                    raw=self.log.redact(out[:2000]),
                    cmd=shown,
                    rc=rc,
                    app=app,
                )
            )
        if not isinstance(machines, list) or not machines:
            return Result.Fail(
                Failure(
                    kind=ErrorKind.MACHINE_NOT_FOUND,
                    title="No machines found",
                    summary=f"no machines found for {app}",
                    causes=("the app has no machines yet", "the machine was destroyed"),
                    suggestions=(
                        "create one with `vibectl deploy`",
                        "check `fly machine list -a $FLY_APP --json`",
                    ),
                    raw="",
                    cmd=shown,
                    rc=rc,
                    app=app,
                )
            )
        pool = [m for m in machines if isinstance(m, dict)]
        if machine_id is not None:
            matches = [m for m in pool if m.get("id") == machine_id]
            if not matches:
                return Result.Fail(
                    Failure(
                        kind=ErrorKind.MACHINE_NOT_FOUND,
                        title="Machine not found",
                        summary=f"machine {machine_id} not found in app {app}",
                        causes=(
                            "FLY_MACHINE_ID is stale or the machine was destroyed",
                        ),
                        suggestions=(
                            "unset FLY_MACHINE_ID to auto-resolve a live machine",
                            "recreate the machine with `vibectl deploy`",
                        ),
                        raw="",
                        cmd=shown,
                        rc=rc,
                        app=app,
                    )
                )
            m = matches[0]
        else:
            # Prefer a live machine over a destroyed one; fall back to the first.
            live = [m for m in pool if m.get("state") != "destroyed"]
            m = (live or pool)[0]
        config = m.get("config") or {}
        info = MachineInfo(
            app=app,
            id=str(m.get("id") or ""),
            name=str(m.get("name") or ""),
            state=str(m.get("state") or ""),
            host_status=str(m.get("host_status") or ""),
            cordoned=bool(m.get("cordoned")),
            region=str(m.get("region") or ""),
            image=_image_str(m.get("image_ref")),
            guest=dict(config.get("guest") or {}),
            mounts=list(config.get("mounts") or []),
            private_ip=str(m.get("private_ip") or ""),
            created_at=str(m.get("created_at") or ""),
            updated_at=str(m.get("updated_at") or ""),
            events=list(m.get("events") or []),
            raw=m,
        )
        self._machine_info_cache[app] = info
        return Result.Ok(info)

    def machine_state(
        self, app: str, machine_id: str | None = None
    ) -> Result[str]:
        """The machine's state string ("started" / "stopped" / ...)."""
        res = self.machine_info(app, machine_id)
        if res.is_err:
            return Result.Fail(res.error_or_raise())
        return Result.Ok(res.value.state)

    # --- write side (all return the raw CommandOutput Result) ------------------

    def start(
        self,
        app: str,
        machine_id: str,
        *,
        live: bool = False,
        renderer=None,
    ) -> Result[CommandOutput]:
        return self.execute(
            ["machine", "start", machine_id, "-a", app],
            label="Starting machine",
            live=live,
            renderer=renderer,
        )

    def stop(
        self,
        app: str,
        machine_id: str,
        *,
        live: bool = False,
        renderer=None,
    ) -> Result[CommandOutput]:
        return self.execute(
            ["machine", "stop", machine_id, "-a", app],
            label="Stopping machine",
            live=live,
            renderer=renderer,
        )

    def wait(
        self,
        app: str,
        machine_id: str,
        *,
        state: str = "started",
        renderer=None,
    ) -> Result[CommandOutput]:
        return self.execute(
            ["machine", "wait", machine_id, "-a", app, "--state", state],
            label="Waiting for machine",
            renderer=renderer,
        )

    def apps_create(self, app: str) -> Result[CommandOutput]:
        return self.execute(["apps", "create", app], label=f"Creating app '{app}'")

    def volumes_create(
        self, app: str, *, region: str, size: int = 5
    ) -> Result[CommandOutput]:
        return self.execute(
            [
                "volumes",
                "create",
                "data",
                "--region",
                region,
                "--size",
                str(size),
                "-a",
                app,
            ],
            label="Creating data volume",
        )

    def secrets_set(self, app: str, pairs: dict[str, str]) -> Result[CommandOutput]:
        """Set secrets. Sensitive by definition: the values appear in argv AND
        are secrets, so the persisted command log suppresses everything."""
        return self.execute(
            ["secrets", "set", "-a", app] + [f"{k}={v}" for k, v in pairs.items()],
            label="Setting secrets",
            sensitive=True,
        )

    def deploy(
        self,
        app: str,
        *,
        cwd: str | None = None,
        live: bool = True,
        renderer=None,
    ) -> Result[CommandOutput]:
        return self.execute(
            ["deploy", "-a", app],
            cwd=cwd,
            label="Deploying image",
            live=live,
            renderer=renderer,
        )

    def app_logs(
        self, app: str, *, live: bool = True, renderer=None
    ) -> Result[CommandOutput]:
        return self.execute(
            ["logs", "-a", app],
            label="Streaming app logs",
            live=live,
            renderer=renderer,
        )

    def machine_exec(
        self,
        app: str,
        machine_id: str,
        remote_cmd: list[str],
        *,
        capture: bool = False,
        sensitive: bool = False,
        live: bool = False,
        renderer=None,
    ) -> Result[CommandOutput] | Result[str]:
        """Run a remote command via ``fly machine exec``.

        flyctl expects ONE string after ``--`` which it word-splits WITHOUT a
        shell; argv tokens are shlex.quote-joined so they split back into the
        same argv. For pipes/compound commands pass ``["sh", "-c", "..."]``.
        ``capture=True`` returns the (redacted) stdout as a string Result.
        """
        cmd_str = " ".join(shlex.quote(a) for a in remote_cmd)
        res = self.execute(
            ["machine", "exec", machine_id, "-a", app, "--", cmd_str],
            label="Running remote command",
            sensitive=sensitive,
            live=live,
            renderer=renderer,
        )
        if res.is_err:
            return Result.Fail(res.error_or_raise())
        if capture:
            return Result.Ok(self.log.redact(res.value.stdout))
        return res

    def proxy(self, app: str, *, port: int = 4096) -> Result[CommandOutput]:
        """Run ``fly proxy``.

        DOCUMENTED EXCEPTION (for PHASE 2): the interactive ``vibectl connect``
        proxy must own a real TTY and stays attached — it cannot go through the
        capture/Result path. PHASE 2 will wire the interactive path through
        :meth:`LocalCLIAdapter.run_attached`-style attached execution; this
        method exists for scripting/testing only.
        """
        return self.execute(
            ["proxy", f"{port}:4096", "-a", app],
            label="Opening fly proxy",
            live=True,
        )


class OpenCodeAPIAdapter:
    """Thin ``Result`` wrapper around :func:`vibectl.api.request``.

    ``api.request`` keeps handling ``--dry-run`` (printing the curl
    equivalent) itself; this adapter only converts the raised
    :class:`CommandError`/:class:`ConfigError` into a ``Result.Fail``.
    """

    def __init__(self, log: ActivityLog, *, dry_run: bool = False) -> None:
        self.log = log
        self.dry_run = dry_run

    def request(
        self, r, method: str, path: str, body: dict | None = None
    ) -> Result[dict]:
        """Call the OpenCode API; a failed call is a ``Result.Fail``.

        ``r`` is the current :class:`vibectl.fly.Runner` (used for the proxy
        port, password and activity log — unchanged from ``api.request``).
        """
        try:
            return Result.Ok(api.request(r, method, path, body=body))
        except CommandError as exc:
            return Result.Fail(exc.failure)
        except ConfigError as exc:
            return Result.Fail(
                Failure(
                    kind=ErrorKind.BAD_INPUT,
                    title="OpenCode API call failed",
                    summary=str(exc),
                    causes=(str(exc),),
                    suggestions=("fix the configuration and retry",),
                    raw="",
                    cmd=f"{method} {path}",
                    rc=2,
                    app=self.log.app,
                )
            )


class LocalCLIAdapter:
    """Local (non-fly) tool lookups and attached runs."""

    def __init__(
        self, log: ActivityLog, cmdlog: CommandLog | None = None,
        *, dry_run: bool = False,
    ) -> None:
        self.log = log
        self.dry_run = dry_run
        self.cmdlog = cmdlog if cmdlog is not None else CommandLog(log=log)

    def which(self, name: str) -> Result[str]:
        """The absolute path of ``name`` on PATH, or a NOT_INSTALLED Failure."""
        found = shutil.which(name)
        if found is None:
            return Result.Fail(
                Failure(
                    kind=ErrorKind.NOT_INSTALLED,
                    title=f"{name} not found on PATH",
                    summary=f"`{name}` is not installed on this machine",
                    causes=(f"the {name} CLI is not installed",),
                    suggestions=(f"install the {name} CLI locally",),
                    raw="",
                    cmd=name,
                    rc=127,
                    app=self.log.app,
                )
            )
        return Result.Ok(found)

    def run_attached(
        self, argv: list[str], env: dict[str, str] | None = None
    ) -> Result[int]:
        """Run ``argv`` with INHERITED stdio, returning its exit code.

        DOCUMENTED EXCEPTION: a full-screen TUI (the local ``opencode`` run by
        ``vibectl connect``) needs a real TTY, so its stdio CANNOT be captured
        — output goes straight to the terminal. A command-log entry is still
        recorded (with a note that the output was not captured).
        """
        started = time.monotonic()
        proc = subprocess.run(argv, env=env, check=False)  # inherits stdio
        duration_s = time.monotonic() - started
        self.cmdlog.persist(
            cmd=list(argv),
            shown=shlex.join(argv),
            cwd=None,
            rc=proc.returncode,
            stdout="(attached run: output not captured)",
            stderr="",
            duration_s=duration_s,
            sensitive=False,
        )
        return Result.Ok(proc.returncode)


@dataclass
class Adapters:
    """The bundle of adapters a command (PHASE 2) receives."""

    fly: FlyAdapter
    api: OpenCodeAPIAdapter
    local: LocalCLIAdapter

    @classmethod
    def build(
        cls, log: ActivityLog, *, verbose: bool = False, dry_run: bool = False
    ) -> Adapters:
        return cls(
            fly=FlyAdapter(log, verbose=verbose, dry_run=dry_run),
            api=OpenCodeAPIAdapter(log, dry_run=dry_run),
            local=LocalCLIAdapter(log, dry_run=dry_run),
        )


__all__ = [
    "Adapters",
    "CommandAdapter",
    "CommandOutput",
    "FlyAdapter",
    "LocalCLIAdapter",
    "MachineInfo",
    "OpenCodeAPIAdapter",
]