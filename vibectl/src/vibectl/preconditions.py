"""Shared precondition checks, returning ``Result`` values (never raising).

PHASE 1 FOUNDATION — NOT YET WIRED INTO ANY COMMAND. PHASE 2 will call
:func:`check` before dispatching a command and render the failure with the
per-command message from :mod:`vibectl.command_errors`.

The checks are pure-ish and easily stubbable: they go through the
adapters (:class:`vibectl.adapters.Adapters`) or plain
``shutil.which``/``vibectl.fly.port_open`` calls, so tests can fake them by
monkeypatching ``vibectl.fly.invoke`` / ``shutil.which`` or passing an
``Adapters`` bundle built over a fake.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from enum import Enum

from . import fly
from .config import Config
from .result import ErrorKind, Failure, Result


class Precondition(str, Enum):
    """Something that must hold before a command can do its job."""

    VM_EXISTS = "vm_exists"
    VM_RUNNING = "vm_running"
    VM_REACHABLE = "vm_reachable"
    FLY_AUTHENTICATED = "fly_authenticated"
    PASSWORD_PRESENT = "password_present"
    LOCAL_OPENCODE_CLI = "local_opencode_cli"
    FLY_INSTALLED = "fly_installed"
    APP_CONFIGURED = "app_configured"


@dataclass(frozen=True)
class Unmet:
    """Why a precondition failed (detail is redacted) + how to fix it."""

    precondition: Precondition
    detail: str  # redacted
    suggestion: str


# Which Failure kind each unmet precondition maps to.
_KIND: dict[Precondition, ErrorKind] = {
    Precondition.VM_EXISTS: ErrorKind.MACHINE_NOT_FOUND,
    Precondition.VM_RUNNING: ErrorKind.MACHINE_STOPPED,
    Precondition.VM_REACHABLE: ErrorKind.PROXY_UNAVAILABLE,
    Precondition.FLY_AUTHENTICATED: ErrorKind.NOT_AUTHENTICATED,
    Precondition.PASSWORD_PRESENT: ErrorKind.BAD_INPUT,
    Precondition.LOCAL_OPENCODE_CLI: ErrorKind.NOT_INSTALLED,
    Precondition.FLY_INSTALLED: ErrorKind.NOT_INSTALLED,
    Precondition.APP_CONFIGURED: ErrorKind.BAD_INPUT,
}


def failure_for(unmet: Unmet) -> Failure:
    """Build the :class:`Failure` for an :class:`Unmet` precondition."""
    return Failure(
        kind=_KIND[unmet.precondition],
        title=f"Precondition not met: {unmet.precondition.value}",
        summary=unmet.detail,
        causes=(unmet.detail,),
        suggestions=(unmet.suggestion,),
        raw="",
        cmd="",
        rc=2,
        app=None,
        precondition=unmet.precondition,
    )


def unmet(pre: Precondition, detail: str, suggestion: str) -> Result[None]:
    """A failed precondition as a ``Result[None]``."""
    return Result.Fail(failure_for(Unmet(pre, detail, suggestion)))


def check(pre: Precondition, *, cfg: Config, adapters) -> Result[None]:
    """Check one precondition; ``Result.Ok(None)`` when it holds.

    ``adapters`` is an :class:`vibectl.adapters.Adapters` bundle (only the
    fields the given precondition needs are touched).
    """
    if pre is Precondition.APP_CONFIGURED:
        if cfg.app:
            return Result.Ok(None)
        return unmet(
            pre,
            "FLY_APP is not set",
            "source the env file written by `vibectl init` (e.g. `source <app>.env`)",
        )
    if pre is Precondition.FLY_INSTALLED:
        if shutil.which("fly"):
            return Result.Ok(None)
        return unmet(
            pre,
            "fly (flyctl) not found on PATH",
            "install flyctl (e.g. `brew install flyctl`) and run `fly auth login`",
        )
    if pre is Precondition.LOCAL_OPENCODE_CLI:
        if shutil.which("opencode"):
            return Result.Ok(None)
        return unmet(
            pre,
            "`opencode` is not on PATH",
            "install the opencode CLI locally (see opencode.ai/docs), "
            "or use `vibectl connect --web`",
        )
    if pre is Precondition.PASSWORD_PRESENT:
        if cfg.password:
            return Result.Ok(None)
        return unmet(
            pre,
            "OPENCODE_PASSWORD is not set",
            "recover it with `vibectl password`, then re-source the env file",
        )
    if pre is Precondition.VM_EXISTS:
        res = adapters.fly.machine_info(cfg.app, cfg.machine_id)
        if res.is_ok:
            return Result.Ok(None)
        failure = res.error_or_raise()
        return Result.Fail(failure)
    if pre is Precondition.VM_RUNNING:
        res = adapters.fly.machine_state(cfg.app, cfg.machine_id)
        if res.is_ok and res.value == "started":
            return Result.Ok(None)
        if res.is_ok:
            return unmet(
                pre,
                f"the VM is {res.value!r}, not 'started'",
                "start it with `vibectl start`",
            )
        return Result.Fail(res.error_or_raise())  # missing machine etc.
    if pre is Precondition.VM_REACHABLE:
        port = cfg.port if cfg.port is not None else 4096
        if fly.port_open(port):
            return Result.Ok(None)
        return unmet(
            pre,
            f"nothing is accepting connections on 127.0.0.1:{port}",
            "start the local proxy with `vibectl connect` (or re-run this command)",
        )
    if pre is Precondition.FLY_AUTHENTICATED:
        res = adapters.fly.execute(["auth", "whoami"], label="Checking fly auth")
        if res.is_ok:
            return Result.Ok(None)
        return Result.Fail(res.error_or_raise())
    return unmet(
        Precondition.VM_EXISTS,  # unreachable, keeps the signature total
        f"unknown precondition: {pre!r}",
        "this is a vibectl bug — please report it",
    )


__all__ = ["Precondition", "Unmet", "check", "failure_for", "unmet"]