"""Typed result pattern: ``Result[T]`` / ``Failure`` / ``ErrorKind``.

PHASE 1 FOUNDATION. Commands still raise :class:`CommandError` today (the CLI's
``main()`` depends on it); PHASE 2 will switch command implementations to
return ``Result`` values instead. Everything here is importable as::

    from vibectl.result import ErrorKind, Failure, Result

``Failure`` doubles as the ``Diagnosis`` (``vibectl.errors.Diagnosis`` is an
alias for it), so :func:`vibectl.ui.render_error` keeps working unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Generic, TypeVar

from .config import ConfigError

T = TypeVar("T")


class ErrorKind(str, Enum):
    """A coarse classification of a failure, for per-command error messages."""

    NOT_AUTHENTICATED = "not_authenticated"      # no/invalid fly API token
    APP_NOT_FOUND = "app_not_found"              # FLY_APP does not exist
    MACHINE_NOT_FOUND = "machine_not_found"      # no (such) machine in the app
    MACHINE_STOPPED = "machine_stopped"         # machine exists but is stopped
    MACHINE_DEGRADED = "machine_degraded"       # machine up but unhealthy
    PROXY_UNAVAILABLE = "proxy_unavailable"     # tunnel / local port trouble
    API_UNAUTHORIZED = "api_unauthorized"       # OpenCode API 401/403
    SESSION_NOT_FOUND = "session_not_found"     # OpenCode API 404
    RATE_LIMITED = "rate_limited"               # HTTP 429 / "too many requests"
    SERVER_ERROR = "server_error"               # OpenCode API 5xx
    PERMISSION_DENIED = "permission_denied"     # 403 / scopes / org membership
    BUILD_FAILED = "build_failed"               # image build / billing / quota
    TRANSIENT = "transient"                     # timeouts, worth a retry
    NOT_INSTALLED = "not_installed"             # fly/opencode missing on PATH
    BAD_INPUT = "bad_input"                     # invalid configuration/usage
    INTERRUPTED = "interrupted"                 # Ctrl-C (exit 130)
    UNKNOWN = "unknown"                         # unmapped failure


@dataclass(frozen=True)
class Failure:
    """A failed command/API call with everything the UI needs to render it.

    ``raw`` and ``cmd`` MUST already be redacted by the caller (they are built
    via the caller's ``redact``). ``log_path`` points at the persisted full
    command log (see :mod:`vibectl.commandlog`) so the UI can say
    "see the full output at ...".
    """

    kind: ErrorKind
    title: str
    summary: str
    causes: tuple[str, ...]
    suggestions: tuple[str, ...]
    raw: str  # redacted raw stderr/stdout
    cmd: str  # redacted shlex-joined command line
    rc: int
    log_path: str | None = None  # persisted command log, when there is one
    app: str | None = None
    # The Precondition whose check produced this failure (guards set it so the
    # per-command error lookup can prefer precondition wording).
    precondition: object | None = None


@dataclass(frozen=True)
class Result(Generic[T]):
    """``Ok(value)`` or ``Fail(failure)`` — no exceptions for expected errors.

    One frozen generic dataclass (not an Ok/Err union) so it is trivial to
    construct and compare in tests: ``Result.Ok(v)``, ``Result.Fail(f)``.
    """

    ok: bool
    value: T | None = None
    error: Failure | None = None

    @classmethod
    def Ok(cls, value: T) -> Result[T]:
        return cls(ok=True, value=value)

    @classmethod
    def Fail(cls, error: Failure) -> Result[T]:
        return cls(ok=False, error=error)

    @property
    def is_ok(self) -> bool:
        return self.ok

    @property
    def is_err(self) -> bool:
        return not self.ok

    def unwrap(self) -> T:
        """The success value; raises if this is a failure (or a valueless Ok)."""
        if not self.ok or self.value is None:
            raise ValueError(f"unwrap() on a {'failure' if not self.ok else 'valueless'} result")
        return self.value

    def error_or_raise(self) -> Failure:
        """The :class:`Failure`; raises if this is a success."""
        if self.error is None or self.ok:
            raise ValueError("error_or_raise() on a success result")
        return self.error


class CommandError(ConfigError):
    """A failed fly/OpenCode command, carrying a structured :class:`Failure`.

    Subclasses :class:`ConfigError` so existing ``except ConfigError`` blocks
    (env-file discard in ``init``, the plain CLI error handler) keep working.
    Moved here from :mod:`vibectl.errors` (still re-exported there as
    ``vibectl.errors.CommandError``). ``str(exc)`` is the failure's summary.
    """

    def __init__(self, failure: Failure) -> None:
        self.failure = failure
        # Backwards-compatible alias: old code reads exc.diagnosis.
        self.diagnosis = failure
        self.rc = failure.rc
        super().__init__(failure.summary)


__all__ = ["ErrorKind", "Failure", "Result", "CommandError"]