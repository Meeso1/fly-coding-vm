"""Persist the FULL captured stdout/stderr of every fly command.

The activity log (``logs/vibectl-<app>.log``) trims raw output to ~400 chars
and drops it entirely for sensitive commands. That makes debugging painful,
so each real (non-dry-run) fly command additionally writes a per-command log
file with EVERYTHING it captured, redacted:

    logs/vibectl-<app>/commands/<UTC ts>-<slug>-<rand>.log

Everything here is BEST-EFFORT: a failure to write a command log must NEVER
break a command. ``sensitive=True`` writes the header but suppresses BOTH
output sections — the output may be a secret that redaction cannot catch
(e.g. ``vibectl password`` recovers ``OPENCODE_PASSWORD`` from the VM, and
that value is not in ``ActivityLog._secrets``).
"""

from __future__ import annotations

import os
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from .log import ActivityLog, default_logs_dir


def command_log_dir(app: str, logs_dir: Path | str | None = None) -> Path:
    """Directory the per-command log files for ``app`` live in."""
    base = Path(logs_dir) if logs_dir is not None else default_logs_dir()
    return base / f"vibectl-{app}" / "commands"


def _slug(cmd: list[str], max_tokens: int = 3) -> str:
    """A short, sanitized form of the command (``fly machine start -a x`` ->
    ``fly-machine-start``): flags and their values are skipped, ids may show
    up to the token cap. Always non-empty."""
    tokens: list[str] = []
    parts = cmd[1:] if cmd and cmd[0] == "fly" else cmd
    i = 0
    while i < len(parts) and len(tokens) < max_tokens:
        tok = parts[i]
        if tok.startswith("-"):
            # skip the flag and, when present, its value
            i += 2 if (i + 1 < len(parts) and "=" not in tok
                        and not parts[i + 1].startswith("-")) else 1
            continue
        tokens.append(tok)
        i += 1
    if cmd and cmd[0] == "fly" and tokens and tokens[0] != "fly":
        tokens.insert(0, "fly")
    slug = re.sub(r"[^a-z0-9]+", "-", " ".join(tokens).lower()).strip("-")
    return slug or "command"


class CommandLog:
    """Writes one full-output log file per executed command (never raises)."""

    def __init__(
        self,
        log: ActivityLog | None = None,
        *,
        app: str | None = None,
        logs_dir: Path | str | None = None,
        redact: Callable[[str], str] | None = None,
    ) -> None:
        """Build from an :class:`ActivityLog` (reusing its app/redact/enabled),
        or explicitly with ``(app, logs_dir, redact)`` (enabled iff logs_dir is
        given). A disabled log (``enabled=False``) persists nothing at all."""
        self._log = log
        if log is not None:
            self.app = log.app
            self.redact: Callable[[str], str] = log.redact
            self._enabled = log.enabled
            self._logs_dir = log.path.parent if log.path is not None else default_logs_dir()
        else:
            self.app = app or "unknown"
            self.redact = redact if redact is not None else (lambda text: text)
            self._enabled = logs_dir is not None
            self._logs_dir = (
                Path(logs_dir) if logs_dir is not None else default_logs_dir()
            )

    @property
    def enabled(self) -> bool:
        return self._enabled

    def persist(
        self,
        *,
        cmd: list[str],
        shown: str,
        cwd: str | None,
        rc: int,
        stdout: str,
        stderr: str,
        duration_s: float,
        sensitive: bool,
    ) -> str | None:
        """Write one command log file and return its path.

        Returns None (and writes nothing) when logging is disabled or the
        write fails. Never raises. ``shown`` is the shlex-joined command line;
        it is redacted here (real secrets appear in ``fly secrets set`` argv).
        On success a SEPARATE pointer line is added to the activity log:
        ``output: <shown> -> <file name>`` (the exact ``-> exit N`` line is
        written by the caller and stays untouched).
        """
        if not self._enabled:
            return None
        try:
            directory = command_log_dir(self.app, self._logs_dir)
            directory.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            path = directory / f"{ts}-{_slug(cmd)}-{uuid.uuid4().hex[:6]}.log"
            when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            shown_redacted = self.redact(shown)
            if sensitive:
                body_out = body_err = "# (output suppressed: sensitive command)"
            else:
                body_out = self.redact(stdout)
                body_err = self.redact(stderr)
            lines = [
                "# vibectl command log",
                f"# when: {when}",
                f"# command: {shown_redacted}",
                f"# cwd: {cwd or '(inherited)'}",
                f"# exit: {rc}",
                f"# duration: {duration_s:.2f}s",
                "# --- stdout ---",
            ]
            if body_out:
                lines += body_out.rstrip("\n").splitlines()
            lines.append("# --- stderr ---")
            if body_err:
                lines += body_err.rstrip("\n").splitlines()
            content = "\n".join(lines) + "\n"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, content.encode("utf-8"))
            finally:
                os.close(fd)
            if self._log is not None:
                self._log.write("output", f"{shown_redacted} -> {path.name}")
            return str(path)
        except Exception:
            return None  # logging must never break a command