"""Fail-fast precondition guards: check per command, raise ``CommandError``.

:func:`require` is the single entry point the commands use: it checks each
:class:`vibectl.preconditions.Precondition` for ONE command (in order) and
raises a :class:`vibectl.result.CommandError` carrying the structured
:class:`~vibectl.result.Failure` (with the failed ``Precondition`` attached,
so :func:`vibectl.ui.command_error` can look up the PER-COMMAND wording).

ALL checks are skipped in ``--dry-run`` — they must not make real fly calls
(dry-run has to work without flyctl, a live app or a network).
"""

from __future__ import annotations

from .preconditions import Precondition, check
from .result import CommandError

_VM_PRECONDITIONS = (Precondition.VM_EXISTS, Precondition.VM_RUNNING)


def require(r, command: str, *pres: Precondition, adapters=None) -> None:
    """Check ``pres`` for ``command``; raise :class:`CommandError` on the first
    unmet one (fail fast, before any real work happens).

    In ``--dry-run`` every check is skipped. On success, when a VM
    precondition was among them, the resolved machine id is memoized onto
    ``r.cfg.machine_id`` so later ``machine_exec``/``machine_id`` calls reuse
    the memoized ``fly machine list --json`` instead of a second fly call.
    """
    if r.cfg.dry_run:
        return
    adapters = adapters if adapters is not None else r.adapters
    for pre in pres:
        res = check(pre, cfg=r.cfg, adapters=adapters)
        if res.is_err:
            failure = res.error_or_raise()
            raise CommandError(failure)
    if r.cfg.machine_id is None and any(p in _VM_PRECONDITIONS for p in pres):
        info = adapters.fly.machine_info(r.cfg.app, r.cfg.machine_id)
        if info.is_ok and info.value is not None:
            r.cfg.machine_id = info.value.id


__all__ = ["require"]