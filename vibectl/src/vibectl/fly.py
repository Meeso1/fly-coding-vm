"""flyctl wrapper: command runner, machine-id resolution, exec, proxy lifecycle."""

from __future__ import annotations

import contextlib
import json
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import ui
from .commandlog import CommandLog
from .config import Config, ConfigError, require_fly
from .errors import CommandError, diagnose_command, diagnose_remote_exec
from .log import ActivityLog
from .result import ErrorKind, Failure


def parse_machine_id(payload: str) -> str:
    """Return the machine id from ``fly machine list -a <app> --json`` output."""
    try:
        machines = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"could not parse `fly machine list --json`: {exc}") from exc
    if not isinstance(machines, list) or not machines:
        raise ConfigError(
            "no machines found for FLY_APP — create one with `vibectl init` / "
            "`vibectl deploy`, or check `fly machine list -a $FLY_APP --json`"
        )
    # Prefer a live machine over a destroyed one; fall back to the first entry.
    live = [m for m in machines if isinstance(m, dict) and m.get("state") != "destroyed"]
    first = (live or machines)[0]
    mid = first.get("id") if isinstance(first, dict) else None
    if not mid:
        raise ConfigError("could not resolve a machine id from `fly machine list --json`")
    return str(mid)


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    """True if something is already accepting connections on the local port."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def wait_for_port(port: int, proc: subprocess.Popen, timeout: float = 15.0) -> bool:
    """Poll until the proxy opens the local port, or the proxy dies / times out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(port):
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


# --- local proxy port: OC_PORT override > recorded <app>.port > auto free ---


def port_file_path(app: str) -> Path:
    """Non-secret runtime state: the local port the proxy currently uses."""
    return Path(f"{app}.port")


def read_port_file(app: str) -> int | None:
    """Recorded port, or None when missing/unreadable (stale files are ignored)."""
    try:
        return int(port_file_path(app).read_text().strip())
    except (OSError, ValueError):
        return None


def write_port_file(app: str, port: int) -> None:
    port_file_path(app).write_text(f"{port}\n")


def _free_local_port() -> int:
    """A currently-free TCP port on 127.0.0.1 (tiny race after close; accepted)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def resolve_port(r: Runner) -> int:
    """Resolve the local proxy port and memoize it on ``r.cfg``.

    ``OC_PORT`` overrides everything. Otherwise: reuse the port recorded in
    ``<app>.port`` if it is currently open (a running ``vibectl connect`` —
    enables a second command to piggyback instead of binding a second proxy),
    else pick a free local port and record it there so later ``prompt``/
    ``sessions`` calls (or an `OC_PORT=<port>` export) can pin it. In
    ``--dry-run`` nothing is written.
    """
    if r.cfg.port is not None:
        return r.cfg.port
    recorded = read_port_file(r.cfg.app)
    if recorded is not None and port_open(recorded):
        r.cfg.port = recorded
        return recorded
    port = _free_local_port()
    r.cfg.port = port
    if r.cfg.dry_run:
        print(f"[dry-run] (would record local proxy port {port} in {r.cfg.app}.port)")
    else:
        write_port_file(r.cfg.app, port)
    return port


@dataclass(frozen=True)
class CommandResult:
    """One executed fly command: argv, exit code, captured output and timing."""

    cmd: list[str] = field(default_factory=list)
    shown: str = ""
    rc: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0


def envelope_field(envelope: dict, key: str) -> object:
    """Read ``key`` from a ``fly <cmd> --json`` envelope, tolerating key casing.

    flyctl documents the ``machine exec --json`` envelope as
    ``{"exit_code": .., "stdout": .., "stderr": ..}``; keys are matched
    case- and underscore-insensitively (``exitCode``/``ExitCode``/``exit_code``
    all resolve) so a flyctl casing change cannot break parsing.
    """
    wanted = key.lower().replace("_", "")
    for name, value in envelope.items():
        if str(name).lower().replace("_", "") == wanted:
            return value
    return None


def invoke(
    cmd: list[str],
    *,
    cwd: str | None = None,
    label: str | None = None,
    live: bool = False,
    renderer=None,
    sensitive: bool = False,
    log: ActivityLog | None = None,
) -> CommandResult:
    """Run a fly command, ALWAYS capturing stdout/stderr (module-level core).

    This is the primitive the phase-2 adapters build on; ``Runner._invoke`` is
    a thin delegate so behavior is identical.

    ``live`` tees output line-by-line (redacted) while still capturing it.
    ``renderer`` — an optional ``renderer(line, stream)`` callable — receives
    every captured line (ALREADY REDACTED; stream is "stdout"/"stderr") and
    replaces the default echo. When it is None the CURRENT behavior is kept:
    redacted lines are written to our stdout/stderr (unless ``sensitive``).
    Spinner labels come from ``label`` or :func:`ui.describe`. ``subprocess``
    stays referenced in THIS module's namespace (tests patch
    ``vibectl.fly.subprocess``).
    """
    redact = log.redact if log is not None else (lambda text: text)
    shown = shlex.join(cmd)

    def run_quiet() -> CommandResult:
        started = time.monotonic()
        proc = subprocess.run(
            cmd, cwd=cwd, text=True, capture_output=True
        )
        return CommandResult(
            cmd=cmd,
            shown=shown,
            rc=getattr(proc, "returncode", 0),
            stdout=getattr(proc, "stdout", "") or "",
            stderr=getattr(proc, "stderr", "") or "",
            duration_s=time.monotonic() - started,
        )

    def run_live() -> CommandResult:
        started = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
        )
        out: list[str] = []
        err: list[str] = []

        def emit(line: str, stream: str) -> None:
            text = redact(line)
            if renderer is not None:
                # Popen stream lines carry a trailing "\n"; renderers route
                # through ui.line/print which adds its own — strip it so a
                # rendered line is not followed by a blank line.
                renderer(text.rstrip("\n"), stream)
            elif not sensitive:
                # legacy raw echo (kept for direct fly.invoke callers; the
                # adapters never get here — they default a renderer for live)
                target = sys.stdout if stream == "stdout" else sys.stderr
                target.write(text)
                target.flush()

        def drain(stream, buffer: list[str], stream_name: str) -> None:
            for line in stream:
                buffer.append(line)
                emit(line, stream_name)

        t_out = threading.Thread(
            target=drain, args=(proc.stdout, out, "stdout"), daemon=True
        )
        t_err = threading.Thread(
            target=drain, args=(proc.stderr, err, "stderr"), daemon=True
        )
        t_out.start()
        t_err.start()
        try:
            rc = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            return CommandResult(
                cmd=cmd,
                shown=shown,
                rc=130,
                stdout="".join(out),
                stderr="".join(err),
                duration_s=time.monotonic() - started,
            )
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        return CommandResult(
            cmd=cmd,
            shown=shown,
            rc=rc,
            stdout="".join(out),
            stderr="".join(err),
            duration_s=time.monotonic() - started,
        )

    with ui.spinner(
        label or ui.describe(cmd[1:]), detail=redact(shown)
    ) as _:
        try:
            return run_live() if live else run_quiet()
        except FileNotFoundError as exc:
            return CommandResult(
                cmd=cmd,
                shown=shown,
                rc=127,
                stderr=f"fly: command not found: {exc}\n",
            )
        except OSError as exc:
            return CommandResult(
                cmd=cmd,
                shown=shown,
                rc=127,
                stderr=f"fly: could not be executed: {exc}\n",
            )


class Runner:
    """Runs fly commands via the adapters, or just prints them in ``--dry-run``.

    Output is NEVER echoed raw by default: everything flyctl prints is
    captured and persisted to the per-command log
    (``logs/vibectl-<app>/commands/``); a ``renderer=`` shows a vibectl-
    formatted stream for live commands, and ``-v/--verbose`` echoes the
    captured (redacted) output afterwards. Failures raise
    :class:`CommandError`.
    """

    def __init__(self, cfg: Config, log: ActivityLog | None = None) -> None:
        self.cfg = cfg
        # A disabled log is a no-op (e.g. a Runner built directly in a test).
        self.log = log if log is not None else ActivityLog(cfg.app, enabled=False)
        # Best-effort full-output command log (no-op when self.log is disabled).
        self.commandlog = CommandLog(log=self.log)
        # The adapter bundle every command goes through (verbose = -v echo).
        from .adapters import Adapters  # local import: adapters imports fly

        self.adapters = Adapters.build(
            self.log, verbose=ui.verbose(), dry_run=cfg.dry_run
        )
        if cfg.password:
            self.log.add_secret(cfg.password)

    # --- execution core ------------------------------------------------------

    def _invoke(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        label: str | None = None,
        live: bool = False,
    ) -> CommandResult:
        """Run a fly command, ALWAYS capturing stdout/stderr.

        Thin delegate to :func:`invoke` (kept as a method for compatibility).
        """
        return invoke(cmd, cwd=cwd, label=label, live=live, log=self.log)

    # --- public API ---------------------------------------------------------

    def run(
        self,
        args: list[str],
        cwd: str | None = None,
        *,
        label: str | None = None,
        live: bool = False,
        quiet: bool = False,
        renderer=None,
    ) -> int:
        """Run a fly command; return its exit code (raise on failure).

        Delegates to :meth:`vibectl.adapters.CommandAdapter.execute`:
        ``cwd`` runs it from another directory (deploy uses a temp copy);
        ``live`` streams through ``renderer`` (default
        ``ui.stdout_renderer``) while still capturing; nothing raw is echoed
        unless ``-v/--verbose``. On failure a :class:`CommandError` (a
        ConfigError subclass carrying a friendly Failure) is raised.
        """
        res = self.adapters.fly.execute(
            args, cwd=cwd, label=label, live=live, renderer=renderer
        )
        if res.is_err:
            raise CommandError(res.error_or_raise())
        return res.value.rc

    def capture(
        self,
        args: list[str],
        cwd: str | None = None,
        *,
        sensitive: bool = False,
        label: str | None = None,
        renderer=None,
    ) -> str:
        """Run a fly command capturing stdout (for JSON / password output).

        ``sensitive`` suppresses logging AND display of the command's output
        (used when recovering ``OPENCODE_PASSWORD`` — the output is itself a
        secret). On failure a :class:`CommandError` is raised.
        """
        res = self.adapters.fly.execute(
            args, cwd=cwd, label=label, sensitive=sensitive, renderer=renderer
        )
        if res.is_err:
            raise CommandError(res.error_or_raise())
        return res.value.stdout

    def machine_id(self) -> str:
        """Resolve the machine id (override, else first entry of `machine list`)."""
        if self.cfg.machine_id:
            return self.cfg.machine_id
        out = self.capture(
            ["machine", "list", "-a", self.cfg.app, "--json"], label="Resolving machine id"
        )
        if self.cfg.dry_run:
            return "<machine-id>"
        return parse_machine_id(out)

    def _exec_args(
        self, remote_cmd: list[str], *, json_out: bool, timeout: int | None
    ) -> list[str]:
        """The ``fly machine exec`` argv for ``remote_cmd`` (shared by both exec paths).

        flyctl expects ONE string after ``--`` which it word-splits WITHOUT a
        shell; argv tokens are ``shlex.quote``-joined so they split back into
        the same argv. ``--timeout <n>`` (seconds; the Machines API defaults to
        only 10 s) goes before ``--`` when given.
        """
        mid = self.machine_id()
        cmd_str = " ".join(shlex.quote(a) for a in remote_cmd)
        args = ["machine", "exec", mid, "-a", self.cfg.app]
        if json_out:
            args.append("--json")
        if timeout is not None:
            args += ["--timeout", str(timeout)]
        args += ["--", cmd_str]
        return args

    def machine_exec(
        self,
        remote_cmd: list[str],
        *,
        capture: bool = False,
        sensitive: bool = False,
        live: bool = False,
        renderer=None,
        timeout: int | None = None,
    ) -> int | str:
        """Run a remote command via ``fly machine exec``.

        flyctl expects ONE string after ``--`` which it word-splits and runs
        WITHOUT a shell. We join argv with ``shlex.quote`` per token so it splits
        back into the same argv. For pipes/compound commands pass
        ``sh -c '...'`` as the remote command. ``renderer`` formats the live
        stream (default ``ui.exec_renderer`` at the call site).
        ``timeout`` (seconds) is passed as ``--timeout <n>``: flyctl itself
        still exits 0 when the REMOTE command exits non-zero (it only prints
        the code), so callers that need to judge the remote outcome must
        parse the captured output themselves or use
        :meth:`machine_exec_json`.
        """
        args = self._exec_args(remote_cmd, json_out=False, timeout=timeout)
        if capture:
            return self.capture(
                args, sensitive=sensitive, label="Running remote command",
                renderer=renderer,
            ).strip()
        return self.run(
            args, label="Running remote command", live=live, renderer=renderer
        )

    def machine_exec_json(
        self, remote_cmd: list[str], *, sensitive: bool = False,
        timeout: int | None = None,
    ) -> dict:
        """Run a remote command via ``fly machine exec --json``; return the envelope.

        The envelope is flyctl's JSON object carrying the REMOTE command's
        ``exit_code``, ``stdout`` and ``stderr`` (key casing tolerated via
        :func:`envelope_field`). Unlike plain ``machine exec`` this is the
        only way to observe a non-zero remote exit: flyctl exits 0 itself.

        A non-zero remote ``exit_code`` is an error: :class:`CommandError` is
        raised with a :class:`~vibectl.result.Failure` whose ``summary`` is
        the remote command's own brief JSON ``error`` when it printed the
        vm-tools convention ``{"ok": false, "error": ...}`` (else "exited
        with code N"), and whose ``raw`` holds the redacted remote
        stdout/stderr. Output that is not a JSON object is also a
        ``CommandError``. In ``--dry-run`` the fly equivalent is printed and
        ``{}`` is returned.
        """
        args = self._exec_args(remote_cmd, json_out=True, timeout=timeout)
        out = self.capture(
            args, sensitive=sensitive, label="Running remote command"
        )
        if self.cfg.dry_run:
            return {}
        shown = shlex.join(["fly", *args])
        try:
            envelope = json.loads(out)
        except json.JSONDecodeError as exc:
            raise CommandError(
                Failure(
                    kind=ErrorKind.UNKNOWN,
                    title="Could not parse `fly machine exec --json`",
                    summary=f"`{shown}` printed something other than JSON: {exc}",
                    causes=("flyctl printed a non-JSON reply",),
                    suggestions=(
                        "re-run with --dry-run to inspect the exact command",
                        "check `vibectl status` / `vibectl logs`",
                    ),
                    raw=self.log.redact(out[:2000]),
                    cmd=shown,
                    rc=2,
                    app=self.cfg.app,
                )
            ) from exc
        if not isinstance(envelope, dict):
            raise CommandError(
                Failure(
                    kind=ErrorKind.UNKNOWN,
                    title="Unexpected `fly machine exec --json` reply",
                    summary=f"`{shown}` did not print a JSON object",
                    causes=("flyctl printed an unexpected reply",),
                    suggestions=("re-run the command",),
                    raw=self.log.redact(out[:2000]),
                    cmd=shown,
                    rc=2,
                    app=self.cfg.app,
                )
            )
        rc = envelope_field(envelope, "exit_code")
        try:
            rc = int(rc) if rc is not None else 0  # type: ignore[arg-type]
        except (TypeError, ValueError):
            rc = 0
        if rc != 0:
            raise CommandError(
                diagnose_remote_exec(
                    cmd=["fly", *args],
                    rc=rc,
                    stdout=str(envelope_field(envelope, "stdout") or ""),
                    stderr=str(envelope_field(envelope, "stderr") or ""),
                    app=self.cfg.app,
                    redact=self.log.redact,
                )
            )
        return envelope

    def sftp_put(self, local: str, remote: str) -> None:
        """Upload ``local`` to ``remote`` on the VM over SFTP (``fly ssh sftp put``).

        ``-q`` suppresses the WireGuard progress output and ``--mode 0600``
        keeps the uploaded file private (prompt files, summaries). The
        transfer goes through flyctl's built-in SSH/SFTP channel on the
        machine's private network — the same flyctl login as every other
        command, no SSH server of our own. ``fly ssh sftp put`` NEVER
        overwrites an existing remote file (it fails instead), so callers
        must pass a unique ``remote`` path (e.g.
        ``/tmp/worker_prompt_<uuid4>.txt``). On failure a
        :class:`CommandError` is raised.
        """
        mid = self.machine_id()
        self.run(
            [
                "ssh", "sftp", "put", local, remote,
                "-a", self.cfg.app, "--machine", mid, "-q", "--mode", "0600",
            ],
            label="Uploading file to the VM",
        )


@contextlib.contextmanager
def proxy_up(r: Runner) -> Iterator[None]:
    """Yield with the local OC port forwarded to the VM's :4096.

    The port comes from :func:`resolve_port` (``OC_PORT`` override /
    `<app>.port` / free port). If an already-open port is reused (e.g. a
    running ``vibectl connect``) no new proxy is started. Otherwise ``fly
    proxy`` is spawned as a CHILD of this process, waits for the local port,
    and terminates it on exit. In ``--dry-run`` it only prints the commands.
    """
    port = resolve_port(r)
    if not r.cfg.dry_run and port_open(port):
        r.log.event("proxy reuse", port=port)
        yield
        return

    cmd = ["fly", "proxy", f"{port}:4096", "-a", r.cfg.app]
    if r.cfg.dry_run:
        print("[dry-run] " + shlex.join(cmd))
        print(f"[dry-run] (wait for 127.0.0.1:{port}, run the client, kill proxy on exit)")
        r.log.event("proxy start (dry-run)", port=port)
        yield
        return

    require_fly(False)
    # stdout dropped; stderr piped into a daemon drain thread so a chatty
    # proxy can never block on a full pipe (kept to include in the diagnosis
    # if the port never opens).
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1
    )
    proxy_err: list[str] = []

    def _drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            proxy_err.append(line)

    threading.Thread(target=_drain, daemon=True).start()
    r.log.event("proxy start", port=port, pid=proc.pid)
    try:
        with ui.spinner(f"Opening fly proxy on 127.0.0.1:{port}…"):
            ok = wait_for_port(port, proc)
        if not ok:
            raise CommandError(
                diagnose_command(
                    cmd=cmd,
                    rc=proc.poll() if proc.poll() is not None else 1,
                    stdout="",
                    stderr="".join(proxy_err)
                    + f"fly proxy did not open 127.0.0.1:{port} in time\n",
                    app=r.cfg.app,
                    redact=r.log.redact,
                )
            )
        yield
    finally:
        r.log.event("proxy stop", port=port)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
