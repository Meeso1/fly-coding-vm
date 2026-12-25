"""vm-tools CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, state
from .github_app import get_or_mint_token, mint_token
from .work import DEFAULT_CODING_MODELS, DEFAULT_MODEL, brief, save_token, start_work


def build_parser() -> argparse.ArgumentParser:
    """The ``vm-tools`` parser (kept as a function so tests can inspect it)."""
    parser = argparse.ArgumentParser(
        prog="vm-tools",
        description="Small CLI tools for a Fly.io coding VM.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_mint = sub.add_parser(
        "mint-gh-token",
        help="Mint a 1h GitHub App installation token scoped to ONE repo; prints it.",
    )
    p_mint.add_argument("repo", help="owner/repo")
    p_mint.add_argument(
        "--save",
        action="store_true",
        help="also store the token in the state DB (tokens table)",
    )

    p_token = sub.add_parser(
        "token",
        help="Print a usable repo-scoped GitHub App token: the stored one while "
        "unexpired, else a freshly minted one (which is stored).",
    )
    p_token.add_argument("repo", help="owner/repo")

    p_work = sub.add_parser(
        "start-work",
        help="Register a work item and delegate it to a repo-rooted worker session "
        "(fire-and-forget: one ~15 s health check, no waiting); prints one JSON line.",
    )
    p_work.add_argument("repo", help="owner/repo")
    p_work.add_argument(
        "branch", nargs="?", default=None, help="branch to check out (default: the repo's default)"
    )
    prompt = p_work.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt-file", metavar="PATH", help="file holding the task text (read here)")
    prompt.add_argument("--task", metavar="TEXT", help="the task text itself")
    p_work.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        metavar="REF",
        help=f"coordinator model pinned on the worker session (default: {DEFAULT_MODEL})",
    )
    p_work.add_argument(
        "--coding-model",
        default=DEFAULT_CODING_MODELS,
        metavar="REFS",
        help="comma-separated ordered fallback list of coding models for subagents "
        f"(default: {DEFAULT_CODING_MODELS})",
    )

    p_watch = sub.add_parser(
        "watch",
        help="Idle watcher: stop this machine when no OpenCode session is busy "
        "(a connected client keeps it awake), recording per-run LLM cost.",
    )
    p_watch.add_argument("--idle-minutes", type=int, default=int(os.environ.get("IDLE_MINUTES", "15")))
    p_watch.add_argument(
        "--max-uptime-hours", type=int, default=int(os.environ.get("MAX_UPTIME_HOURS", "12"))
    )
    p_watch.add_argument("--port", type=int, default=int(os.environ.get("OC_PORT", "4096")))
    p_watch.add_argument("--poll-seconds", type=int, default=30)

    state.add_state_parser(sub)
    return parser


def _fail(exc: BaseException) -> int:
    """Report a failure briefly on stderr; stdout stays clean."""
    print(f"vm-tools: {brief(exc)}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "mint-gh-token":
        try:
            token = mint_token(args.repo)
            if args.save:
                print(save_token(args.repo, token=token), file=sys.stderr)
        except Exception as exc:
            return _fail(exc)
        print(token)
        return 0

    if args.command == "token":
        try:
            token = get_or_mint_token(args.repo)
        except Exception as exc:
            return _fail(exc)
        print(token)
        return 0

    if args.command == "start-work":
        result = start_work(
            args.repo,
            args.branch,
            prompt_file=args.prompt_file,
            task=args.task,
            model=args.model,
            coding_model=args.coding_model,
        )
        print(json.dumps(result.to_json()))
        return 0 if result.ok else 1

    if args.command == "state":
        return state.run(args.state_args)

    if args.command == "watch":
        from . import watch

        return watch.run(
            idle_minutes=args.idle_minutes,
            max_uptime_hours=args.max_uptime_hours,
            port=args.port,
            poll_seconds=args.poll_seconds,
        )

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
