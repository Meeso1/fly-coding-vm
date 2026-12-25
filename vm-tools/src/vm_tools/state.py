"""``vm-tools state <METHOD> [flags]``: JSON-only access to the shared SqliteStore.

Used on the VM by agents and skills, and remotely by ``vibectl``'s
``ExecStore`` through ``fly machine exec``. Stdout is exactly one JSON line:
``{"ok": true, "data": ...}`` or ``{"ok": false, "error": "<brief>"}``, with
exit code 0 / 1. Nothing else is printed on stdout (no Rich, spinners or
logs) and usage errors are reported through the same JSON envelope.

Files passed with ``--file``/``--prompt-file``/``--sessions-json-file`` are
read on the machine where this runs (the VM).

Migrations normally run at VM boot (``entrypoint.sh``). As an idempotent
fallback every data method first makes sure the schema exists, so reads and
writes also work on a fresh DB before the boot migration has run. Two methods
never touch the schema: ``migrate`` (it reports the steps it applies itself)
and ``schema-version`` — a PURE read that reports the raw ``schema_version``
value (``0`` for an unmigrated DB). Plan §2 has the local side
(``vibectl``'s ``ExecStore``) verify that raw version and refuse an
unknown/newer schema; a lazy migration here would silently answer 2 for an
unmigrated VM and defeat that refusal.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shared import CURRENT_SCHEMA_VERSION, SqliteStore, migrate

__all__ = ["METHODS", "UsageError", "add_state_parser", "build_parser", "ensure_schema", "run"]


class UsageError(ValueError):
    """An argparse usage problem, raised so it becomes the JSON error envelope."""


class _JsonArgumentParser(argparse.ArgumentParser):
    """``ArgumentParser`` whose ``error()`` raises ``UsageError`` instead of exiting."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


# --- handlers: (args, store) -> JSON-able data ------------------------------


def _read_text(path: str) -> str:
    """Read a UTF-8 text file on this machine."""
    return Path(path).read_text(encoding="utf-8")


def _migrate(args: argparse.Namespace, store: SqliteStore) -> dict:
    return migrate(store.db_path)


def _schema_version(args: argparse.Namespace, store: SqliteStore) -> dict:
    return {"version": store.schema_version()}


def _get_state(args: argparse.Namespace, store: SqliteStore) -> dict:
    return {"value": store.get_state(args.key)}


def _set_state(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.set_state(args.key, args.value, boot_id=args.boot_id)


def _get_pin(args: argparse.Namespace, store: SqliteStore) -> dict | None:
    return store.get_pin()


def _set_pin(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.set_pin(args.expiry, args.boot_id)


def _get_token(args: argparse.Namespace, store: SqliteStore) -> dict | None:
    return store.get_token(args.repo)


def _set_token(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.set_token(args.repo, args.token, args.expires_at)


def _create_work_item(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.create_work_item(
        args.id, _read_text(args.prompt_file), args.repo, args.branch, args.source, args.starter_sid
    )


def _get_work_item(args: argparse.Namespace, store: SqliteStore) -> dict | None:
    return store.get_work_item(args.id)


def _set_status(args: argparse.Namespace, store: SqliteStore) -> dict:
    if args.status != "succeeded":
        raise ValueError("status must be 'succeeded' (failed is derived, never stored)")
    return store.set_status(args.work_item, args.status)


def _list_work_items(args: argparse.Namespace, store: SqliteStore) -> list[dict]:
    return store.list_work_items()


def _link_session(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.link_session(args.work_item, args.sid, args.role)


def _links_for(args: argparse.Namespace, store: SqliteStore) -> list[dict]:
    return store.links_for(args.sid)


def _add_failure(args: argparse.Namespace, store: SqliteStore) -> dict:
    if (args.text is None) == (args.file is None):
        raise UsageError("exactly one of --text or --file is required")
    text = args.text if args.text is not None else _read_text(args.file)
    return store.add_failure(args.work_item, text)


def _list_failures(args: argparse.Namespace, store: SqliteStore) -> list[dict]:
    return store.list_failures(args.work_item)


def _add_run(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.add_run(
        args.started_at,
        args.stopped_at,
        args.reason,
        args.llm_cost,
        args.total_cost,
        _read_text(args.sessions_json_file),
    )


def _list_runs(args: argparse.Namespace, store: SqliteStore) -> list[dict]:
    return store.list_runs()


def _put_summary(args: argparse.Namespace, store: SqliteStore) -> dict:
    return store.put_summary(args.sid, _read_text(args.file))


def _get_summary(args: argparse.Namespace, store: SqliteStore) -> dict | None:
    content = store.get_summary(args.sid)
    return None if content is None else {"content": content}


# --- the method table -------------------------------------------------------

_FlagAdder = Callable[[argparse.ArgumentParser], None]


def _flag(*args, **kwargs) -> _FlagAdder:
    """Turn ``add_argument`` arguments into a reusable adder for the method table."""

    def add(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(*args, **kwargs)

    return add


_WORK_ITEM = _flag("--work-item", required=True, metavar="ID", help="work item ID")
_SID = _flag("--sid", required=True, metavar="SID", help="OpenCode session ID")
_ID = _flag("--id", required=True, metavar="ID", help="work item ID (UUIDv4, generated by the caller)")


@dataclass(frozen=True)
class _Method:
    """One ``vm-tools state <name>`` invocation: its flags and its handler."""

    name: str
    help: str
    handler: Callable[[argparse.Namespace, SqliteStore], object]
    flags: tuple[_FlagAdder, ...] = ()


METHODS: tuple[_Method, ...] = (
    _Method("migrate", "Apply pending schema migrations (idempotent).", _migrate),
    _Method("schema-version", "Current schema version of the state DB.", _schema_version),
    _Method(
        "get-state",
        "Read one single-valued state key.",
        _get_state,
        (_flag("--key", required=True, help="state key, e.g. opencode_password"),),
    ),
    _Method(
        "set-state",
        "Upsert one single-valued state key.",
        _set_state,
        (
            _flag("--key", required=True, help="state key"),
            _flag("--value", required=True, help="state value"),
            _flag("--boot-id", default=None, help="boot_id to tag the row with"),
        ),
    ),
    _Method("get-pin", "Read the connect pin.", _get_pin),
    _Method(
        "set-pin",
        "Write the connect pin.",
        _set_pin,
        (
            _flag("--expiry", type=float, required=True, help="expiry epoch seconds"),
            _flag("--boot-id", required=True, help="boot_id of the current boot"),
        ),
    ),
    _Method(
        "get-token",
        "Read the repo-scoped GitHub App token.",
        _get_token,
        (_flag("--repo", required=True, help="owner/repo"),),
    ),
    _Method(
        "set-token",
        "Store a repo-scoped GitHub App token.",
        _set_token,
        (
            _flag("--repo", required=True, help="owner/repo"),
            _flag("--token", required=True, help="the token"),
            _flag("--expires-at", type=float, required=True, help="expiry epoch seconds"),
        ),
    ),
    _Method(
        "create-work-item",
        "Register a work item (status pending) with its prompt text.",
        _create_work_item,
        (
            _ID,
            _flag("--prompt-file", required=True, metavar="PATH", help="prompt text file on this machine"),
            _flag("--repo", required=True, help="owner/repo"),
            _flag("--branch", default=None, help="branch"),
            _flag("--source", default="session", choices=("session", "cli"), help="session (default) or cli"),
            _flag("--starter-sid", default=None, metavar="SID", help="calling global session, if any"),
        ),
    ),
    _Method("get-work-item", "Read one work item.", _get_work_item, (_ID,)),
    _Method(
        "set-status",
        "Set the positive 'succeeded' marker on a work item.",
        _set_status,
        (_WORK_ITEM, _flag("--status", required=True, help="only 'succeeded' is accepted")),
    ),
    _Method("list-work-items", "List all work items.", _list_work_items),
    _Method(
        "link-session",
        "Link a session to a work item (worker or starter).",
        _link_session,
        (_WORK_ITEM, _SID, _flag("--role", required=True, help="worker or starter")),
    ),
    _Method("links-for", "List explicit links involving a session.", _links_for, (_SID,)),
    _Method(
        "add-failure",
        "Add a free-text failure note to a work item.",
        _add_failure,
        (
            _WORK_ITEM,
            _flag("--text", default=None, help="failure note"),
            _flag("--file", default=None, metavar="PATH", help="read the note from this file instead"),
        ),
    ),
    _Method("list-failures", "List failure notes, optionally for one work item.", _list_failures, (_flag("--work-item", default=None, metavar="ID", help="work item ID"),)),
    _Method(
        "add-run",
        "Record one VM run (watcher metrics).",
        _add_run,
        (
            _flag("--started-at", type=float, required=True, help="epoch seconds"),
            _flag("--stopped-at", type=float, required=True, help="epoch seconds"),
            _flag("--reason", required=True, help="idle or max_uptime"),
            _flag("--llm-cost", type=float, required=True, help="USD"),
            _flag("--total-cost", type=float, required=True, help="USD"),
            _flag("--sessions-json-file", required=True, metavar="PATH", help="JSON file with the per-session rows"),
        ),
    ),
    _Method("list-runs", "List recorded VM runs.", _list_runs),
    _Method(
        "put-summary",
        "Store a session's task summary from a file.",
        _put_summary,
        (_SID, _flag("--file", required=True, metavar="PATH", help="summary markdown file on this machine")),
    ),
    _Method("get-summary", "Read a session's task summary.", _get_summary, (_SID,)),
)

_BY_NAME = {method.name: method for method in METHODS}


# --- parsers and entry point ------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """The ``vm-tools state`` parser: one subparser per method, JSON-safe errors."""
    parser = _JsonArgumentParser(
        prog="vm-tools state", description="VM state access; prints exactly one JSON line."
    )
    sub = parser.add_subparsers(
        dest="method", required=True, metavar="METHOD", parser_class=_JsonArgumentParser
    )
    for method in METHODS:
        method_parser = sub.add_parser(method.name, help=method.help, description=method.help)
        for add in method.flags:
            add(method_parser)
    return parser


class _InnerHelpAction(argparse.Action):
    """``vm-tools state --help``: show the method list of the inner parser."""

    def __init__(self, option_strings, dest, help=None) -> None:
        super().__init__(option_strings, dest, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        build_parser().print_help()
        parser.exit()


def add_state_parser(subparsers) -> argparse.ArgumentParser:
    """Register ``state`` on the vm-tools top-level parser.

    Everything after ``state`` is handed to ``run()`` untouched, so the
    method parser (which raises instead of exiting on usage errors) owns
    the whole JSON contract.
    """
    parser = subparsers.add_parser(
        "state",
        help="VM state access, one JSON line per call (see `vm-tools state --help`)",
        add_help=False,
    )
    parser.add_argument("state_args", nargs=argparse.REMAINDER, metavar="METHOD [FLAGS]")
    parser.add_argument("-h", "--help", action=_InnerHelpAction, help="show this help message and exit")
    return parser


def _brief(exc: BaseException) -> str:
    """A one-line error message; never multi-line, never echoing argument values."""
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    text = str(exc) or exc.__class__.__name__
    if text.startswith("unrecognized arguments"):
        return "unrecognized arguments"  # the rejected values may hold a token
    return " ".join(text.split())


#: Methods that never ensure the schema. ``migrate`` reports the steps it
#: applies itself; ``schema-version`` is a pure read that must report the RAW
#: version (``0`` for an unmigrated DB) so ``ExecStore``'s version check can
#: refuse an unknown/newer schema — migrating lazily here would answer
#: ``CURRENT_SCHEMA_VERSION`` for an unmigrated VM and silence that refusal.
_PURE_READ = frozenset({"migrate", "schema-version"})


def ensure_schema(store: SqliteStore) -> None:
    """Make sure the schema exists so a method can touch the tables.

    Cheap and idempotent: one read of ``schema_version``; ``migrate`` runs only
    when the version is behind. A newer schema is left alone — the caller
    (``ExecStore``) refuses it. Prints nothing.
    """
    if store.schema_version() < CURRENT_SCHEMA_VERSION:
        migrate(store.db_path)


def run(argv: list[str]) -> int:
    """Run ``vm-tools state <argv>``, print the JSON reply and return the exit code."""
    try:
        args = build_parser().parse_args(argv)
        method = _BY_NAME[args.method]
        store = SqliteStore()
        if method.name not in _PURE_READ:  # pure reads never touch the schema
            ensure_schema(store)
        data = method.handler(args, store)
        reply = json.dumps({"ok": True, "data": data}, allow_nan=False)
        code = 0
    except Exception as exc:  # every failure becomes the error envelope
        reply = json.dumps({"ok": False, "error": _brief(exc)})
        code = 1
    print(reply)
    return code
