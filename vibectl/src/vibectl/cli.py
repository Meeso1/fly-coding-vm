"""vibectl CLI entrypoint: local setup (`init`) and control of a coding VM on Fly."""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__, commands, ui
from .config import ConfigError, load
from .errors import CommandError
from .fly import Runner
from .log import ActivityLog
from .provision import init as init_cmd

_PASSWORD_COMMANDS = frozenset(
    {"connect", "proxy", "prompt", "sessions", "messages", "failures", "work"}
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vibectl",
        description="Set up and control a coding VM on Fly (runs where flyctl is installed).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the fly/curl commands instead of running them (no fly/network needed)",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="disable Rich spinners/colors; plain output (also via NO_COLOR / VIBECTL_PLAIN)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="also echo the raw (redacted) output of invoked commands "
        "(by default it is only persisted to logs/vibectl-<app>/commands/)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init",
        help="one-time setup for a NEW app: create app + volume + secrets, write <app>.env",
    )
    p_init.add_argument("app", help="Fly app name (globally unique)")
    p_init.add_argument(
        "--region",
        help="region for machine + volume (default: fly.toml's primary_region); "
        "recorded in <app>.env as FLY_REGION",
    )
    p_init.add_argument("--volume-size", type=int, default=5, help="volume GB (default: 5)")
    p_init.add_argument(
        "--env-file", help="env file to write (default: <app>.env); source it before other commands"
    )
    p_init.add_argument(
        "--password", help="reuse an explicit OPENCODE_PASSWORD instead of generating one"
    )
    p_init.add_argument(
        "--github-app-id", help="GitHub App id; default: $GITHUB_APP_ID"
    )
    p_init.add_argument(
        "--pem", help="path to the GitHub App private key (.pem); default: $GITHUB_APP_PRIVATE_KEY"
    )
    p_init.add_argument(
        "--openrouter-key", help="OpenRouter key; default: $OPENROUTER_API_KEY"
    )
    p_init.add_argument(
        "--deploy", action="store_true", help="also run `fly deploy` after the setup steps"
    )

    sub.add_parser("start", help="start the machine + wait until started")
    sub.add_parser("stop", help="stop the machine")
    p_status = sub.add_parser(
        "status", help="ONE line: app (vm name id): on/off/degraded/missing"
    )
    p_status.add_argument("--json", action="store_true", help="print a JSON object")
    p_config = sub.add_parser(
        "config",
        help="VM configuration (guest, mounts, image, ...; NO events)",
    )
    p_config.add_argument(
        "--json", action="store_true", help="print raw machine JSON"
    )
    p_events = sub.add_parser(
        "events", help="VM event log (NO config dump)"
    )
    p_events.add_argument(
        "--range",
        dest="event_range",
        default=None,
        metavar="start:end",
        help="show only events start:end (1-based, inclusive, newest-first as "
        "returned; an empty side means first/last, e.g. --range 3: or --range :10)",
    )
    p_events.add_argument(
        "--lines", type=int, default=None, help="show only the most recent N events"
    )
    p_events.add_argument("--json", action="store_true", help="print raw JSON")
    p_logs = sub.add_parser("logs", help="fly logs (or --watcher for watcher.log)")
    p_logs.add_argument("--watcher", action="store_true", help="tail watcher.log via fly machine exec")
    p_logs.add_argument("--lines", type=int, default=100)
    p_exec = sub.add_parser(
        "exec", help="run a command on the VM (ONE string after --, no shell)"
    )
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER, help="remote command; put -- before it")
    sub.add_parser("password", help="print OPENCODE_PASSWORD recovered from the VM")
    p_connect = sub.add_parser(
        "connect", aliases=["proxy"], help="own a fly proxy + run the opencode TUI (or --web)"
    )
    p_connect.add_argument("--web", action="store_true", help="open web UI; Ctrl-C stops the proxy")
    p_prompt = sub.add_parser("prompt", help="create a session + POST a prompt through the proxy")
    p_prompt.add_argument("text", help="prompt text")
    p_prompt.add_argument("--title", default="vibectl prompt")
    p_prompt.add_argument("--dir", dest="directory", default="/root")
    p_sessions = sub.add_parser(
        "sessions", help="list sessions with per-session cost (GET /api/session)"
    )
    p_sessions.add_argument(
        "--json", action="store_true", help="print raw JSON (flat list, or the grouped report)"
    )
    p_sessions.add_argument(
        "--grouped",
        action="store_true",
        help="one row per work item: the explicitly linked sessions plus their "
        "parentID children, an effective status (pending/running/succeeded/"
        "failed) and the group cost (a shared starter's cost divided equally "
        "by its work items); ungrouped sessions keep their own bucket",
    )
    p_failures = sub.add_parser(
        "failures",
        help="dump the agent-written free-text failure notes from the VM's state DB",
    )
    p_failures.add_argument(
        "--work-item", help="only this work item's notes (default: all of them)"
    )
    p_failures.add_argument("--json", action="store_true", help="print raw JSON")
    p_work = sub.add_parser(
        "work",
        help="start a work item directly: upload <prompt-file> to the VM and run "
        "vm-tools start-work there (no connect session, no starter)",
    )
    p_work.add_argument("prompt_file", help="local file with the worker prompt text")
    p_work.add_argument(
        "--repo",
        required=True,
        help="owner/repo to clone into /root/work on the VM",
    )
    p_work.add_argument(
        "--model",
        default=commands.DEFAULT_MODEL,
        help=f"the coordinator/planning model pinned on the worker session "
        f"(default: {commands.DEFAULT_MODEL})",
    )
    p_work.add_argument(
        "--coding-model",
        default=commands.DEFAULT_CODING_MODELS,
        metavar="REFS",
        help="comma-separated ORDERED fallback refs for coding subagents "
        f"(default: {commands.DEFAULT_CODING_MODELS})",
    )
    p_msgs = sub.add_parser(
        "messages",
        help="show one session's metadata + full conversation, oldest first "
        "(GET /api/session/{id} + cursor-paginated /api/session/{id}/message)",
    )
    p_msgs.add_argument("sid", help="session id (ses_...) — see `vibectl sessions`")
    p_msgs.add_argument("--json", action="store_true", help="print raw JSON (session + messages)")
    p_msgs.add_argument("--full", action="store_true", help="do not truncate message text")
    p_msgs.add_argument(
        "--range",
        dest="msg_range",
        default=None,
        metavar="start:end",
        help="show only messages start:end of the oldest-first list "
        "(1-based, inclusive; an empty side means first/last, e.g. --range 3: or --range :10)",
    )
    sub.add_parser(
        "metrics",
        help="show per-VM-run LLM cost from the VM's state DB (vm-tools state list-runs)",
    )
    sub.add_parser("deploy", help="fly deploy -a $FLY_APP")
    return parser


def _dispatch(args: argparse.Namespace, r) -> int:
    """Delegate to the structured command implementations (commands.py)."""
    cmd = args.command
    if cmd == "init":
        return init_cmd(r, args)
    if cmd == "start":
        return commands.cmd_start(args, r)
    if cmd == "stop":
        return commands.cmd_stop(args, r)
    if cmd == "status":
        return commands.cmd_status(args, r)
    if cmd == "config":
        return commands.cmd_config(args, r)
    if cmd == "events":
        return commands.cmd_events(args, r)
    if cmd == "logs":
        return commands.cmd_logs(args, r)
    if cmd == "exec":
        return commands.cmd_exec(args, r)
    if cmd == "password":
        return commands.cmd_password(args, r)
    if cmd in ("connect", "proxy"):
        return commands.cmd_connect(args, r)
    if cmd == "prompt":
        return commands.cmd_prompt(args, r)
    if cmd == "sessions":
        return commands.cmd_sessions(args, r)
    if cmd == "failures":
        return commands.cmd_failures(args, r)
    if cmd == "work":
        return commands.cmd_work(args, r)
    if cmd == "messages":
        return commands.cmd_messages(args, r)
    if cmd == "metrics":
        return commands.cmd_metrics(args, r)
    if cmd == "deploy":
        return commands.cmd_deploy(args, r)
    return 2


def main(argv: list[str] | None = None) -> int:
    """Parse args, load env-only config, dispatch; return the process exit code."""
    args = _parser().parse_args(argv)
    ui.set_plain(bool(args.plain))
    ui.set_verbose(bool(args.verbose))
    app = args.app if args.command == "init" else (os.environ.get("FLY_APP") or "unknown")
    log = ActivityLog(app=app, dry_run=args.dry_run)
    raw_argv = argv if argv is not None else sys.argv[1:]
    log.event("invoke", command=args.command, args=" ".join(raw_argv))
    try:
        # `vibectl init <app>` carries the app as its CLI argument; it must work
        # before any env file exists, so no FLY_APP requirement there.
        cfg = load(
            args.dry_run,
            need_password=args.command in _PASSWORD_COMMANDS,
            app=args.app if args.command == "init" else None,
        )
        r = Runner(cfg, log=log)
        # one shared updating status line per command (replaced by the final
        # output); disabled for --dry-run so its prints stay byte-clean
        with ui.job(f"vibectl {args.command}", enabled=not args.dry_run):
            rc = _dispatch(args, r)
        log.event("exit", rc=rc)
        return rc
    except CommandError as exc:
        log.event("error", message=str(exc))
        # short, COMMAND-SPECIFIC error (never the raw flyctl text as the
        # headline); the full output stays in the persisted command log
        ui.command_error(args.command, exc.failure)
        # keep flyctl's real rc when it is a valid exit code; HTTP statuses
        # (401/404/429/…) from the API path would be truncated by the shell
        rc = exc.rc if 0 < exc.rc < 126 else 2
        return rc
    except ConfigError as exc:
        log.event("error", message=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        log.event("error", message="interrupted")
        ui.warn("aborted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())