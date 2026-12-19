"""User-facing output: data on stdout, status/decoration on stderr.

Two consoles: ``data_console`` (stdout — command output, JSON) and
``status_console`` (stderr — the single status line, warnings, error panels).
Interactive mode shows ONE updating status line per vibectl command (a
spinner + the current step, on stderr); intermediate steps update that same
line in place and leave no lines behind, and the line is cleared right before
the command's final result is printed — the final output REPLACES it.
Everything here is gated by :func:`interactive`: in plain mode (not a TTY,
``NO_COLOR``/``VIBECTL_PLAIN``/``CI``, ``TERM=dumb``, or the ``--plain`` flag)
spinners are no-ops and status lines are silent or plain, so piped/``--json``
output stays byte-clean. Errors are the exception: :func:`render_error` ALWAYS
renders (to stderr), just without ANSI in plain mode. Only the foreground
(command/main) thread may write decoration: background/daemon threads are
silent so they cannot corrupt a running TUI (see :func:`foreground`).
"""

from __future__ import annotations

import os
import re
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

_plain_override: bool | None = None
_verbose: bool = False
_job_active: bool = False  # a ui.job() wraps the current command (line or not)
_job_enabled: bool = False  # a single-line job is active for this command
_job = None  # the lazily-created rich.status.Status, or None

data_console = Console(highlight=False)
status_console = Console(stderr=True, highlight=False)


def set_plain(plain: bool) -> None:
    """Record the ``--plain`` CLI flag (None = auto from env/TTY)."""
    global _plain_override
    _plain_override = plain


def interactive() -> bool:
    """True when Rich spinners/status decoration may be used.

    False when ``--plain`` was passed, when env asks for plain
    (``NO_COLOR``/``VIBECTL_PLAIN``/``CI``, ``TERM=dumb``), or when stderr is
    not a TTY (pipes, tests). Checked lazily on every call so ``set_plain``
    and env changes take effect immediately.
    """
    if _plain_override:
        return False
    if os.environ.get("NO_COLOR") or os.environ.get("VIBECTL_PLAIN") or os.environ.get("CI"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def foreground() -> bool:
    """True only for the thread that owns the terminal (the command thread).

    All status/decoration writes go through this module's globals, which are
    not thread-safe, and they draw on the single stderr status line. Daemon
    threads (notably the ``connect_pin`` refresher) run while a full-screen TUI
    owns the terminal; letting them create/update the spinner line corrupts the
    display. Console decoration is therefore restricted to the main thread:
    background work must stay silent and log through :class:`ActivityLog`.

    Public so other modules (e.g. the adapters' verbose echo) can honour the
    same invariant. Live-stream renderers run on drone threads but go through
    :func:`line`, which is intentionally NOT gated — that output is the
    foreground command's streamed result, not status decoration.
    """
    return threading.current_thread() is threading.main_thread()


def _spinner_text(label: str, detail: str | None = None) -> str:
    """The markup shown on the (single) status line for a running step."""
    return f"[bold cyan]{label}…[/]" if not detail else (
        f"[bold cyan]{label}…[/] [dim]{detail}[/]"
    )


def _ensure_job() -> None:
    """Lazily start the shared status line for the current command."""
    global _job
    if _job_enabled and _job is None and interactive():
        _job = status_console.status("[dim]…[/]", spinner="dots")
        _job.start()  # Status.start() -> Live.start()


def settle() -> None:
    """Stop/clear the single live status line (idempotent).

    Keeps ``_job_enabled`` True so a LATER step can start a fresh single
    line (e.g. `init --deploy`). No-op in plain mode / when no line is up.
    """
    global _job
    if not foreground():
        return
    if _job is not None:
        try:
            _job.stop()
        except Exception:
            pass  # decoration must never break a command
        finally:
            _job = None


def _reset() -> None:
    global _job, _job_enabled
    settle()
    _job_enabled = False


@contextmanager
def job(initial_label: str = "", *, enabled: bool = True) -> Iterator[None]:
    """Wrap one whole vibectl command: a single updating status line.

    The line is created lazily (on the first spinner/step) so pre-work
    prints stay byte-clean; every intermediate step updates the SAME line
    in place, and output functions (:func:`line`, :func:`table`, error
    renderers, …) settle it so the final result replaces the line.
    ``enabled=False`` (dry-run), ``--verbose`` and plain/non-interactive
    mode run the command with NO line at all.
    """
    global _job_enabled, _job_active
    _reset()
    _job_active = True
    if enabled and interactive() and not verbose():
        _job_enabled = True
    try:
        yield
    finally:
        _reset()
        _job_active = False


def spinner(label: str, *, detail: str | None = None) -> Iterator[None] | object:
    """Rich status spinner (interactive) or a silent no-op (plain mode).

    Inside a :func:`job` this just updates the SHARED status line (no
    independent spinner — the line persists across steps); inside a
    disabled job (dry-run / verbose / plain) it is a silent no-op.
    Background threads always get a no-op (see :func:`foreground`).
    """
    if not foreground():
        return _NullSpinner()
    if _job_active:
        if _job_enabled:
            _ensure_job()
            if _job is not None:
                _job.update(status=_spinner_text(label, detail))
        return _NullSpinner()
    if verbose() or not interactive():
        return _NullSpinner()
    return status_console.status(_spinner_text(label, detail), spinner="dots")


class _NullSpinner:
    """Context manager that prints nothing (keeps capsys output byte-clean)."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def success(msg: str) -> None:
    """Final-result line (interactive): settles the status line first."""
    if not foreground():
        return
    settle()
    if interactive():
        status_console.print(f"[green]✓[/] {msg}")


def step(msg: str) -> None:
    """Update the shared status line; leaves NO permanent line."""
    if not foreground():
        return
    if _job_active:
        if _job_enabled:
            _ensure_job()
            if _job is not None:
                _job.update(status=f"[dim]·[/] {msg}")
        return
    if interactive():
        status_console.print(f"[dim]·[/] {msg}")


def warn(msg: str) -> None:
    if not foreground():
        return
    settle()  # clear the live line before printing the warning
    if interactive():
        status_console.print(f"[yellow]⚠ {msg}[/]")
    else:
        # a warning is worth one plain line even when piped
        print(f"warning: {msg}", file=sys.stderr)


def command_output(
    stdout: str, stderr: str, *, already_streamed: bool = False
) -> None:
    """Write captured command output back to the matching streams.

    Matches the old inherited-stdio semantics: a command's stdout goes to OUR
    stdout, its stderr to OUR stderr. ``already_streamed`` (live/tee mode)
    means the lines were echoed as they arrived — nothing more to print.
    Empty parts are skipped.
    """
    if not foreground():
        return
    settle()  # final data replaces the live status line
    if already_streamed:
        return
    if stdout:
        sys.stdout.write(stdout if stdout.endswith("\n") else stdout + "\n")
        sys.stdout.flush()
    if stderr:
        sys.stderr.write(stderr if stderr.endswith("\n") else stderr + "\n")
        sys.stderr.flush()


def render_error(diagnosis) -> None:  # Diagnosis (avoid a circular import)
    """Render a Diagnosis to stderr — ALWAYS (errors must never vanish).

    Background threads are the exception: they must not draw over a running
    TUI; their errors belong in the activity log instead.
    """
    if not foreground():
        return
    settle()  # clear the live status line first
    lines = [
        f"✗ {diagnosis.title}",
        "",
        f"  What happened: {diagnosis.summary}",
        "",
        "  Likely cause(s):",
    ]
    lines += [f"    • {c}" for c in diagnosis.causes] or ["    • unknown"]
    lines += ["", "  Try this:"]
    lines += [f"    • {s}" for s in diagnosis.suggestions] or ["    • re-run the command"]
    if diagnosis.raw:
        lines += ["", "  Raw output (redacted):"]
        lines += [f"    | {ln}" for ln in diagnosis.raw.rstrip("\n").splitlines()]
    text = "\n".join(lines)
    if interactive():
        status_console.print(
            Panel(
                Text(text),  # literal body: raw output can contain brackets
                title="[bold red]Command failed[/]",
                border_style="red",
                expand=False,
            )
        )
    else:
        print(text, file=sys.stderr)


# --- human labels for fly commands -------------------------------------------

_LABELS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("machine", "start"), "Starting machine"),
    (("machine", "wait"), "Waiting for machine"),
    (("machine", "list"), "Resolving machine id"),
    (("machine", "stop"), "Stopping machine"),
    (("machine", "status"), "Fetching machine status"),
    (("machine", "exec"), "Running remote command"),
    (("machine", "restart"), "Restarting machine"),
    (("apps", "create"), "Creating app"),
    (("volumes", "create"), "Creating data volume"),
    (("secrets", "set"), "Setting secrets"),
    (("deploy",), "Deploying image"),
    (("logs",), "Streaming logs"),
    (("proxy",), "Opening fly proxy"),
)


def describe(args: list[str]) -> str:
    """A human label for a fly subcommand's args (used as spinner text)."""
    for prefix, label in _LABELS:
        if tuple(args[: len(prefix)]) == prefix:
            return label
    return "Running fly" + (f" {args[0]}" if args else "")


def api_label(method: str, path: str) -> str:
    """Spinner label for an OpenCode API call."""
    if path.endswith("/prompt"):
        return "Sending prompt"
    if path == "/api/session" and method == "POST":
        return "Creating session"
    if path.startswith("/api/session/") and path.endswith("/message"):
        return "Fetching messages"
    if path.startswith("/api/session/"):
        return "Fetching session"
    if path == "/api/session":
        return "Fetching sessions"
    return f"Calling OpenCode API ({method} {path})"


# --- PHASE 2 foundation: color gating, plain lines, tables, renderers ----------


def set_verbose(verbose: bool) -> None:
    """Record the ``--verbose`` CLI flag (PHASE 2 wires the actual flag)."""
    global _verbose
    _verbose = verbose


def verbose() -> bool:
    """True when command output should be echoed (PHASE 2 reads this)."""
    return _verbose


def color_enabled() -> bool:
    """True when ANSI color may be used (NOT plain: ``--plain`` /
    ``NO_COLOR`` / ``VIBECTL_PLAIN`` / ``CI`` / ``TERM=dumb`` off, and stdout
    is a TTY). Under pytest's capsys this is False (not a TTY)."""
    if _plain_override:
        return False
    if os.environ.get("NO_COLOR") or os.environ.get("VIBECTL_PLAIN") or os.environ.get("CI"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def line(text: str, *, style: str | None = None, stream: str = "stdout") -> None:
    """One line of output — byte-clean (NO ANSI) when color is off.

    When color is on, the text goes through ``Text(text, style=...)``
    (literal text, never markup parsing) with ``soft_wrap``/``highlight``
    off. ``stream`` is "stdout" (data_console) or "stderr" (status_console).
    """
    settle()  # final data replaces the live status line
    if not color_enabled():
        print(text, file=sys.stdout if stream == "stdout" else sys.stderr)
        return
    console = data_console if stream == "stdout" else status_console
    console.print(Text(text, style=style), soft_wrap=True, highlight=False)


def state_line(text: str, state_style: str) -> None:
    """One-line status for the phase-2 single-line command result.

    ``state_style`` is a Rich style: "green" (ok), "red" (failed),
    "yellow" (degraded/unmet), "grey50"/"dim" (pending/skipped).
    """
    line(text, style=state_style)


def status_line(prefix: str, state_text: str, state_style: str) -> None:
    """The one-line `vibectl status` result on stdout: ``<prefix><state>``.

    ONLY the state token is styled (``prefix`` is plain). Byte-clean plain
    ``print`` when color is off (tests / piping).
    """
    settle()  # final data replaces the live status line
    if not color_enabled():
        print(prefix + state_text)
        return
    data_console.print(
        Text.assemble((prefix, ""), (state_text, state_style)),
        soft_wrap=True,
        highlight=False,
    )


def command_error(command: str, failure, *, precondition=None) -> None:
    """A short, command-specific error on STDERR — ALWAYS rendered.

    First line: ``✗ vibectl <command>: <per-command message>`` (from
    :func:`vibectl.command_errors.message_for`, looked up by the failed
    Precondition when one is known, else by the Failure's ErrorKind).
    Then optional ``cause:`` / ``hint:`` / ``full output: <log path>`` lines.
    With ``-v/--verbose`` a redacted raw excerpt is included too. The
    UNDERLYING flyctl error is never the headline.
    """
    settle()  # clear the live status line first
    from .command_errors import message_for  # lazy: avoids an import cycle

    pre = precondition if precondition is not None else getattr(
        failure, "precondition", None
    )
    if pre is not None:
        message = message_for(command, pre) or message_for(command, failure.kind)
    else:
        message = message_for(command, failure.kind)

    head = f"✗ vibectl {command}: {message}"
    body: list[str] = [f"  detail: {failure.summary}"]
    if failure.causes:
        body.append(f"  cause: {failure.causes[0]}")
    if failure.suggestions:
        body.append(f"  hint: {failure.suggestions[0]}")
    if failure.log_path:
        body.append(f"  full output: {failure.log_path}")
    if verbose() and failure.raw:
        body.append("  raw output (redacted):")
        body += [
            f"    | {ln}" for ln in failure.raw.rstrip("\n").splitlines()[:10]
        ]
    if not color_enabled():
        print(head, file=sys.stderr)
        for text_line in body:
            print(text_line, file=sys.stderr)
        return
    status_console.print(Text(head, style="red"), soft_wrap=True, highlight=False)
    for text_line in body:
        status_console.print(
            Text(text_line, style="dim"), soft_wrap=True, highlight=False
        )


def table(
    headers: list[str],
    rows: list[list[object]],
    *,
    title: str | None = None,
) -> None:
    """A small table on stdout: Rich Table when color is on, else plain
    aligned columns (byte-clean, no ANSI)."""
    settle()  # final data replaces the live status line
    if color_enabled():
        rich_table = Table(title=title)
        for header in headers:
            rich_table.add_column(header)
        for row in rows:
            rich_table.add_row(
                *[cell if isinstance(cell, Text) else Text(str(cell)) for cell in row]
            )
        data_console.print(rich_table)
        return
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def fmt(cells: list[object]) -> str:
        return "  ".join(
            str(c).ljust(widths[i]) for i, c in enumerate(cells)
        ).rstrip()

    if title:
        print(title)
    print(fmt(headers))
    for row in rows:
        print(fmt(row))


# --- middle-layer renderers (PHASE 2 passes these as renderer= to fly.invoke) --
#
# A renderer receives an ALREADY-REDACTED line + its stream name
# ("stdout"/"stderr"), formats it and routes it through ui.line — NEVER a raw
# sys.stdout.write of the line. Keep them simple and unit-testable.

_LEVEL_RE = re.compile(r"\[(info|warn(?:ing)?|error|debug)\]", re.IGNORECASE)
_LEVEL_STYLE = {
    "info": "cyan",
    "warn": "yellow",
    "warning": "yellow",
    "error": "red",
    "debug": "dim",
}
_DEPLOY_MILESTONE_RE = re.compile(
    r"(image|machine|deploy|builder|build|complete|success|fail)", re.IGNORECASE
)


def _level_style(line_text: str) -> str | None:
    m = _LEVEL_RE.search(line_text)
    return _LEVEL_STYLE.get(m.group(1).lower()) if m else None


def stdout_renderer(line_text: str, stream: str) -> None:
    """Generic command output: colorize ``[level]`` tokens, else plain."""
    line(line_text, style=_level_style(line_text), stream=stream)


def logs_renderer(line_text: str, stream: str) -> None:
    """App log lines: dimmed (tolerates unparseable lines — they just pass
    through ui.line, dim)."""
    line(line_text, style="dim", stream=stream)


def deploy_renderer(line_text: str, stream: str) -> None:
    """Deploy output: milestones (image/machine/build/complete/...) stand out,
    everything else is dimmed."""
    style = "bold" if _DEPLOY_MILESTONE_RE.search(line_text) else "dim"
    line(line_text, style=_level_style(line_text) or style, stream=stream)


def exec_renderer(line_text: str, stream: str) -> None:
    """Remote exec output: prefixed so it can be told apart from local output."""
    line(f"vm │ {line_text}", style=_level_style(line_text), stream=stream)


__all__ = [
    "data_console",
    "status_console",
    "interactive",
    "set_plain",
    "job",
    "settle",
    "spinner",
    "success",
    "step",
    "warn",
    "command_output",
    "render_error",
    "describe",
    "api_label",
    # phase-2 foundation
    "color_enabled",
    "line",
    "state_line",
    "status_line",
    "table",
    "command_error",
    "set_verbose",
    "verbose",
    "stdout_renderer",
    "logs_renderer",
    "deploy_renderer",
    "exec_renderer",
]