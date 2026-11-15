"""The structured, vibectl-formatted commands (phase 2).

``cli._dispatch`` delegates here. Every command:

- goes through the :class:`~vibectl.adapters.Adapters` bundle on ``r``
  (one memoized ``fly machine list --json`` per invocation),
- fails fast via :func:`vibectl.guards.require` when a precondition is
  unmet (per-command wording from :mod:`vibectl.command_errors`),
- NEVER propagates flyctl's raw output: streaming commands pass a
  ``renderer=`` (a middle layer from :mod:`vibectl.ui`), quiet commands
  print only their own short vibectl lines (raw output is persisted to the
  per-command log and echoed only with ``-v/--verbose``).

Interactive runs show ONE updating status line for the whole command (via
:func:`vibectl.ui.job`): each fly step updates that same line in place and
leaves nothing behind; the command's final output replaces the line.

``vibectl status``/`config`/`events` are built from the STRUCTURED
``fly machine list -a <app> --json`` payload — never by parsing
``fly machine status`` text.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import webbrowser

from rich.text import Text

from . import ui
from .api import _fmt_ms, _parse_range
from .config import ConfigError
from .errors import CommandError, Diagnosis, ErrorKind
from .fly import Runner, proxy_up, resolve_port
from .guards import require
from .pin import connect_pin
from .preconditions import Precondition
from .result import Result

Args = argparse.Namespace

WATCHER_LOG = "/data/logs/watcher.log"
PASSWORD_PATH = "/data/state/opencode_password"

# Style tokens for the one-line status (see _state_label).
_STYLE_MISSING = "grey50"


def _machine_info(r: Runner) -> Result:
    """The memoized machine info for ``r.cfg`` (one fly call per bundle)."""
    return r.adapters.fly.machine_info(r.cfg.app, r.cfg.machine_id)


# --- the one-line status ------------------------------------------------------


def _state_label(m) -> tuple[str, str]:
    """Map a :class:`~vibectl.adapters.MachineInfo` to ``(label, style)``.

    ``on`` (green): started, host ok, not cordoned. ``off`` (red): stopped.
    YELLOW: anything up-but-unavailable / transitional (the concrete reason:
    ``starting``/``stopping``/``host unreachable``/``cordoned``...).
    ``missing`` (gray): destroyed or no such app/machine.
    """
    if m.state == "destroyed":
        return "missing", _STYLE_MISSING
    if m.cordoned:
        return "cordoned", "yellow"
    if m.state == "started":
        if m.host_status != "ok":
            return "host unreachable", "yellow"
        return "on", "green"
    if m.state == "stopped":
        return "off", "red"
    if m.host_status != "ok":
        return "host unreachable", "yellow"
    # starting / stopping / replacing / created / pending / paused / ...
    return (m.state or "unknown"), "yellow"


def _status_json(app: str, m=None, *, label: str = "missing") -> dict:
    return {
        "app": app,
        "name": m.name if m is not None else None,
        "id": m.id if m is not None else None,
        "state": label,
        "raw_state": m.state if m is not None else None,
    }


def cmd_status(args: Args, r: Runner) -> int:
    """ONE line: ``[app] ([vm name] [id]): <state>`` — nothing else."""
    as_json = getattr(args, "json", False)
    if r.cfg.dry_run:
        # prints "[dry-run] fly machine list -a <app> --json"; no state guess
        r.adapters.fly.execute(
            ["machine", "list", "-a", r.cfg.app, "--json"],
            label="Resolving machine info",
        )
        return 0
    res = _machine_info(r)
    if res.is_err:
        failure = res.error_or_raise()
        if failure.kind in (ErrorKind.APP_NOT_FOUND, ErrorKind.MACHINE_NOT_FOUND):
            if as_json:
                ui.settle()
                print(json.dumps(_status_json(r.cfg.app), indent=2))
            else:
                ui.status_line(f"{r.cfg.app} (-): ", "missing", _STYLE_MISSING)
            return 0
        raise CommandError(failure)  # e.g. not authenticated: a real error
    m = res.value
    label, style = _state_label(m)
    if as_json:
        ui.settle()
        print(json.dumps(_status_json(r.cfg.app, m, label=label), indent=2))
        return 0
    if label == "missing":  # destroyed: keep the placeholder, not the dead id
        ui.status_line(f"{m.app} (-): ", label, style)
    else:
        ui.status_line(f"{m.app} ({m.name} {m.id}): ", label, style)
    return 0


# --- VM configuration (NO events) --------------------------------------------


def cmd_config(args: Args, r: Runner) -> int:
    """The VM configuration as a key/value table (no events — see `events`)."""
    if r.cfg.dry_run:
        r.adapters.fly.execute(
            ["machine", "list", "-a", r.cfg.app, "--json"],
            label="Reading VM configuration",
        )
        return 0
    res = _machine_info(r)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    m = res.value
    if getattr(args, "json", False):
        ui.settle()
        print(json.dumps(m.raw, indent=2))
        return 0
    guest = m.guest or {}
    mounts = ", ".join(
        f"{mt.get('path', '?')} ({mt.get('size_gb', '?')}GB on {mt.get('volume', '?')})"
        for mt in (m.mounts or [])
    ) or "-"
    restart = dict((m.raw.get("config") or {}).get("restart") or {})
    process_group = dict(
        (m.raw.get("config") or {}).get("env") or {}
    ).get("FLY_PROCESS_GROUP") or "-"
    rows: list[list[object]] = [
        ["app", m.app],
        ["name", m.name or "-"],
        ["id", m.id or "-"],
        ["region", m.region or "-"],
        ["state", m.state or "-"],
        ["host status", m.host_status or "-"],
        ["image", m.image or "-"],
        ["cpu kind", guest.get("cpu_kind", "-")],
        ["cpus", guest.get("cpus", "-")],
        ["memory", f"{guest.get('memory_mb', '-')} MB"],
        ["mounts", mounts],
        ["private ip", m.private_ip or "-"],
        ["process group", process_group],
        ["restart policy", restart.get("policy", "-")],
        ["created", m.created_at or "-"],
        ["updated", m.updated_at or "-"],
    ]
    ui.table(["key", "value"], rows, title=f"VM configuration: {m.app}")
    return 0


# --- VM event log (NO config dump) -------------------------------------------


def _event_info(e: dict) -> str:
    """The interesting bits of an event's ``request.exit_event``."""
    exit_event = (e.get("request") or {}).get("exit_event") or {}
    bits: list[str] = []
    if exit_event.get("exit_code") is not None:
        bits.append(f"exit_code={exit_event['exit_code']}")
    if exit_event.get("requested_stop"):
        bits.append("requested_stop")
    if exit_event.get("oom_killed"):
        bits.append("oom_killed")
    return " ".join(bits)


_EVENT_STATUS_STYLE = {
    "started": "green",
    "stopped": "red",
    "exit": "red",
    "starting": "yellow",
    "stopping": "yellow",
    "create": "green",
}


def cmd_events(args: Args, r: Runner) -> int:
    """The VM event log (``MachineInfo.events``, newest-first as returned)."""
    if r.cfg.dry_run:
        r.adapters.fly.execute(
            ["machine", "list", "-a", r.cfg.app, "--json"],
            label="Reading VM event log",
        )
        return 0
    res = _machine_info(r)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    events = list(res.value.events or [])
    total = len(events)
    spec = getattr(args, "event_range", None)
    if getattr(args, "lines", None) is not None:
        spec = f":{args.lines}"  # the most recent N == first N of newest-first
    if spec is not None:
        lo, hi = _parse_range(spec, total)  # same 1-based inclusive semantics
        events = events[lo:hi]
    if getattr(args, "json", False):
        ui.settle()
        print(json.dumps(events, indent=2))
        return 0
    if not events:
        ui.settle()
        print("(no events)")
        return 0
    rows: list[list[object]] = []
    for e in events:
        status = str(e.get("status") or "?")
        style = _EVENT_STATUS_STYLE.get(status.lower(), "dim")
        rows.append(
            [
                _fmt_ms(e.get("timestamp")),
                Text(status, style=style),  # styled cell; str() in plain mode
                str(e.get("type") or "?"),
                str(e.get("source") or "?"),
                _event_info(e),
            ]
        )
    ui.table(["TIME", "STATE", "EVENT", "SOURCE", "INFO"], rows)
    return 0


# --- start / stop (spinner phases + own success lines) -----------------------


def cmd_start(args: Args, r: Runner) -> int:
    """Start the VM and wait until it is ready (idempotent-ish: already-on
    prints an info line and returns 0 without calling start/wait)."""
    if r.cfg.dry_run:
        mid = r.machine_id()  # prints the [dry-run] equivalents
        r.log.event("machine start", mid=mid)
        r.adapters.fly.start(r.cfg.app, mid)
        r.adapters.fly.wait(r.cfg.app, mid)
        return 0
    require(r, "start", Precondition.VM_EXISTS)
    m = _machine_info(r).unwrap()
    r.log.event("machine start", mid=m.id)
    if m.state == "started":
        ui.line(f"VM {m.name or m.id} already running", style="dim")
        return 0
    ui.step("Starting VM…")
    res = r.adapters.fly.start(r.cfg.app, m.id)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    ui.step("Waiting for VM to be ready…")
    res = r.adapters.fly.wait(r.cfg.app, m.id)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    r.adapters.fly.clear_cache()
    ui.line("VM started", style="green")
    return 0


def cmd_stop(args: Args, r: Runner) -> int:
    """Stop the VM (already-stopped prints an info line and returns 0)."""
    if r.cfg.dry_run:
        mid = r.machine_id()
        r.log.event("machine stop", mid=mid)
        r.adapters.fly.stop(r.cfg.app, mid)
        return 0
    require(r, "stop", Precondition.VM_EXISTS)
    m = _machine_info(r).unwrap()
    r.log.event("machine stop", mid=m.id)
    if m.state == "stopped":
        ui.line(f"VM {m.name or m.id} already stopped", style="dim")
        return 0
    ui.step("Stopping VM…")
    res = r.adapters.fly.stop(r.cfg.app, m.id)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    r.adapters.fly.clear_cache()
    ui.line("VM stopped", style="green")
    return 0


# --- logs / exec / password ---------------------------------------------------


def cmd_logs(args: Args, r: Runner) -> int:
    """Stream app logs (works while stopped) or the watcher log (needs VM)."""
    if getattr(args, "watcher", False):
        require(r, "logs", Precondition.VM_RUNNING)
        return int(
            r.machine_exec(
                ["tail", "-n", str(getattr(args, "lines", 100)), WATCHER_LOG],
                live=True,
                renderer=ui.exec_renderer,
            )
        )
    res = r.adapters.fly.app_logs(r.cfg.app, live=True, renderer=ui.logs_renderer)
    if res.is_err:
        raise CommandError(res.error_or_raise())
    return res.value.rc


def cmd_exec(args: Args, r: Runner) -> int:
    """Run a remote command (ONE string after ``--``) on the VM."""
    remote = list(args.cmd)
    if remote and remote[0] == "--":
        remote = remote[1:]
    if not remote:
        raise ConfigError(
            "usage: vibectl exec -- <command> [args...]  (ONE string after --, no shell)"
        )
    require(r, "exec", Precondition.VM_RUNNING)
    return int(r.machine_exec(remote, live=True, renderer=ui.exec_renderer))


def cmd_password(args: Args, r: Runner) -> int:
    """Recover OPENCODE_PASSWORD from the VM and print it RAW (its purpose)."""
    require(r, "password", Precondition.VM_RUNNING)
    out = r.machine_exec(["cat", PASSWORD_PATH], capture=True, sensitive=True)
    if not r.cfg.dry_run:
        ui.settle()  # raw password must replace the status line
        print(out)
    return 0


# --- connect / proxy (preconditions + pin + proxy) ---------------------------


def _connect(args: Args, r: Runner) -> int:
    url = f"http://127.0.0.1:{resolve_port(r)}"
    r.log.event("connect", web=bool(args.web))
    # The connect pin keeps the idle watcher from stopping the VM while a
    # client is attached; proxy_up owns the fly proxy child.
    with connect_pin(r), proxy_up(r):
        if args.web:
            ui.settle()
            print(f"Web UI: {url}  (password = $OPENCODE_PASSWORD); Ctrl-C stops the proxy")
            if r.cfg.dry_run:
                print(f"[dry-run] (would open {url} in a browser and hold the proxy)")
            else:
                webbrowser.open(url)
                try:
                    signal.pause()
                except KeyboardInterrupt:
                    pass
        else:
            oc_cmd = ["opencode", "--server", url]
            if r.cfg.dry_run:
                print("[dry-run] OPENCODE_PASSWORD=$OPENCODE_PASSWORD " + shlex.join(oc_cmd))
            else:
                env = {**os.environ, "OPENCODE_PASSWORD": r.cfg.password or ""}
                ui.settle()  # a full-screen TUI must not inherit the spinner line
                rc = subprocess.run(oc_cmd, env=env, check=False).returncode
                if rc != 0:
                    raise CommandError(
                        Diagnosis(
                            title="opencode TUI exited with an error",
                            summary=f"`{shlex.join(oc_cmd)}` exited with code {rc}",
                            causes=(
                                "the local proxy/server was not reachable",
                                "the OPENCODE_PASSWORD was wrong",
                            ),
                            suggestions=(
                                "start the proxy with `vibectl connect` and retry",
                                "recover the password with `vibectl password`",
                            ),
                            raw="",
                            cmd=shlex.join(oc_cmd),
                            rc=rc,
                            log_path=None,
                            app=r.cfg.app,
                            kind=ErrorKind.UNKNOWN,
                        )
                    )
    # leaving the context removes the pin and terminates the proxy child
    return 0


def cmd_connect(args: Args, r: Runner) -> int:
    """Own a fly proxy + run the opencode TUI (or ``--web`` browser UI)."""
    require(r, args.command, Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    if not args.web:
        require(r, args.command, Precondition.LOCAL_OPENCODE_CLI)
    ui.step("Opening the local fly proxy…")
    return _connect(args, r)


# --- prompt / sessions / messages / metrics (guards around the api module) ---


def cmd_prompt(args: Args, r: Runner) -> int:
    from .api import prompt as api_prompt

    require(r, "prompt", Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    api_prompt(r, args.text, title=args.title, directory=args.directory)
    return 0


def cmd_sessions(args: Args, r: Runner) -> int:
    from .api import sessions as api_sessions

    require(r, "sessions", Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    api_sessions(r, as_json=args.json)
    return 0


def cmd_messages(args: Args, r: Runner) -> int:
    from .api import messages as api_messages

    require(r, "messages", Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    api_messages(
        r, args.sid, as_json=args.json, full=args.full, msg_range=args.msg_range
    )
    return 0


def cmd_metrics(args: Args, r: Runner) -> int:
    from .metrics import show_metrics

    require(r, "metrics", Precondition.VM_RUNNING)
    show_metrics(r)
    return 0


def cmd_deploy(args: Args, r: Runner) -> int:
    from .provision import deploy_from

    require(r, "deploy", Precondition.FLY_INSTALLED)
    return deploy_from(r, r.cfg.region)


__all__ = [
    "cmd_config",
    "cmd_connect",
    "cmd_deploy",
    "cmd_events",
    "cmd_exec",
    "cmd_logs",
    "cmd_metrics",
    "cmd_messages",
    "cmd_password",
    "cmd_prompt",
    "cmd_sessions",
    "cmd_start",
    "cmd_status",
    "cmd_stop",
]