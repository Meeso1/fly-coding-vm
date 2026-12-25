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
import uuid
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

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
PASSWORD_STATE_KEY = "opencode_password"

# `vibectl work`: the direct delegation flow (plan §7).
WORKER_PROMPT_DIR = "/tmp"
#: Must exceed start-work's ~15s health check (the exec API caps it at 600).
START_WORK_TIMEOUT = 60
#: The coordinator/planning model pinned on the worker session.
DEFAULT_MODEL = "openrouter/tencent/hy4"
#: The ordered coding-subagent fallbacks (plan: GLM first, Devstral second).
DEFAULT_CODING_MODELS = (
    "openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512"
)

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
    """Recover OPENCODE_PASSWORD from the VM's state DB and print it RAW (its purpose)."""
    require(r, "password", Precondition.VM_RUNNING)
    from .state import ExecStore

    value = ExecStore(r).get_state(PASSWORD_STATE_KEY)
    if r.cfg.dry_run:
        return 0  # the fly equivalent was printed; nothing reached the VM
    if not value:
        raise ConfigError(
            f"no {PASSWORD_STATE_KEY} in the VM's state DB — the VM image predates "
            "`vm-tools state`; deploy the updated image"
        )
    ui.settle()  # raw password must replace the status line
    print(value)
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
    if getattr(args, "grouped", False):
        return _grouped_sessions(args, r)
    api_sessions(r, as_json=args.json)
    return 0


def _grouped_sessions(args: Args, r: Runner) -> int:
    """``vibectl sessions --grouped``: one row per work item with status + cost.

    Reads the work items and their explicit links from the VM's state DB
    (:class:`~vibectl.state.ExecStore`), then a FULLY paginated
    ``GET /api/session`` (plus the active sessions) through the proxy, and
    groups per plan §§5-6/§9. Cost conservation is computed at read time
    (nothing frozen). ``--json`` emits each group with a ``sessions[]``
    array retaining the individual costs (and each member's ``share``).
    """
    from . import api, grouped
    from .state import ExecStore

    store = ExecStore(r)  # schema check first: fail fast on an outdated image
    items = store.list_work_items()
    with proxy_up(r):
        sessions = api.all_sessions(r)
        active = api.active_session_ids(r)
    if r.cfg.dry_run:
        return 0  # the fly/curl equivalents were printed; nothing reached the VM
    links = store.links_for_many(str(s.get("id")) for s in sessions if s.get("id"))
    report = grouped.build_report(sessions, items, links, active=active)
    r.log.event(
        "sessions grouped",
        work_items=len(report["groups"]),
        ungrouped=report["ungrouped"] is not None,
        sessions=report["session_count"],
    )
    ui.settle()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return 0
    ui.table(
        ["WORK ITEM", "STATUS", "COST", "REPO", "SESS", "SESSIONS"],
        grouped.report_rows(report),
        title=f"work items: {r.cfg.app}",
    )
    print(grouped.total_line(report))
    return 0


def _fmt_epoch(value: object) -> str:
    """Epoch seconds -> 'YYYY-MM-DD HH:MM:SS UTC' ('?' on garbage)."""
    try:
        return datetime.fromtimestamp(
            float(value), tz=timezone.utc  # type: ignore[arg-type]
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def cmd_failures(args: Args, r: Runner) -> int:
    """Dump the agent-written free-text failure notes (plan §8)."""
    require(r, "failures", Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    from .state import ExecStore

    rows = ExecStore(r).list_failures(getattr(args, "work_item", None))
    if r.cfg.dry_run:
        return 0
    ui.settle()
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("(no failure notes)")
        return 0
    for row in rows:
        when = _fmt_epoch(row.get("created_at"))
        work_item = str(row.get("work_item_id") or "?")
        description = str(row.get("description") or "").rstrip()
        first, *rest = description.splitlines() or [""]
        print(f"{when}  {work_item}  {first}")
        for line in rest:
            print(f"{'':20}  {line}")
    return 0


def _worker_prompt_path() -> str:
    """A unique remote path for one prompt upload (`fly ssh sftp put` never overwrites)."""
    return f"{WORKER_PROMPT_DIR}/worker_prompt_{uuid.uuid4()}.txt"


def _parse_repo(repo: str) -> str:
    """``owner/repo`` (everything else is a usage error, not a fly call)."""
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise ConfigError(f"--repo must be owner/repo, got {repo!r}")
    return f"{owner}/{name}"


def _start_work_reply(out: str, cmd: list[str], r: Runner) -> dict:
    """The ``{"ok": ...}`` object from start-work's captured stdout."""
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            reply = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(reply, dict):
            return reply
    raise CommandError(
        Diagnosis(
            kind=ErrorKind.UNKNOWN,
            title="Unreadable start-work reply",
            summary=f"`{shlex.join(cmd)}` printed no JSON line",
            causes=("the output was not the vm-tools JSON report",),
            suggestions=("re-run the command", "check `vibectl logs --watcher`"),
            raw=r.log.redact(out[:2000]),
            cmd=shlex.join(cmd),
            rc=2,
            log_path=None,
            app=r.cfg.app,
        )
    )


def cmd_work(args: Args, r: Runner) -> int:
    """Start a work item DIRECTLY from the CLI (plan §7 "direct flow").

    No ``vibectl connect``, no starter session: the local prompt file is
    uploaded to a unique ``/tmp/worker_prompt_<uuid4>.txt`` on the VM (SFTP,
    ``0600`` — the exec request is limited to 16 KiB), then
    ``vm-tools start-work <owner/repo> --prompt-file ... --model ...
    --coding-model ...`` runs there with a timeout that exceeds its ~15 s
    health check. Fire-and-forget: the command prints the returned brief
    error (non-zero exit) or the work item ID + worker SID, and never waits
    on the worker. The VM is NEVER auto-started (``require`` fails with the
    usual "start it with `vibectl start`" hint).
    """
    require(r, "work", Precondition.VM_RUNNING, Precondition.PASSWORD_PRESENT)
    repo = _parse_repo(args.repo)
    prompt = Path(args.prompt_file)
    if not prompt.is_file():
        raise ConfigError(f"prompt file not found: {args.prompt_file}")
    remote = _worker_prompt_path()
    cmd = [
        "vm-tools", "start-work", repo,
        "--prompt-file", remote,
        "--model", args.model,
        "--coding-model", args.coding_model,
    ]
    r.sftp_put(str(prompt), remote)
    out = str(r.machine_exec(cmd, capture=True, timeout=START_WORK_TIMEOUT))
    if r.cfg.dry_run:
        return 0  # the fly equivalents were printed; nothing reached the VM
    reply = _start_work_reply(out, cmd, r)
    ui.settle()
    work_item = reply.get("work_item_id")
    if reply.get("ok") is True:
        r.log.event(
            "work started", work_item=str(work_item), sid=str(reply.get("worker_sid"))
        )
        print(f"work item: {work_item}")
        print(f"worker session: {reply.get('worker_sid')}")
        print(f"state: {reply.get('state') or 'running'}")
        return 0
    hint = (
        f" `vibectl sessions --grouped` / `vibectl failures"
        f"{' --work-item ' + str(work_item) if work_item else ''}`"
    )
    raise CommandError(
        Diagnosis(
            kind=ErrorKind.UNKNOWN,
            title="start-work failed",
            summary=str(reply.get("error") or "start-work reported a failure")
            + (f" (work item {work_item})" if work_item else ""),
            causes=(str(reply.get("error") or "the delegation aborted before a worker ran"),),
            suggestions=(
                f"inspect the linked sessions and notes with{hint}",
                "check `vibectl logs --watcher`",
            ),
            raw=r.log.redact(out[:2000]),
            cmd=shlex.join(cmd),
            rc=1,
            log_path=None,
            app=r.cfg.app,
        )
    )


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
    "cmd_failures",
    "cmd_logs",
    "cmd_metrics",
    "cmd_messages",
    "cmd_password",
    "cmd_prompt",
    "cmd_sessions",
    "cmd_start",
    "cmd_status",
    "cmd_stop",
    "cmd_work",
]