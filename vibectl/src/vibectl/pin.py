"""Keep the VM from being idle-stopped while ``vibectl connect`` is running.

On connect a freshness pin is written to the VM's state DB through
``vm-tools state set-pin`` (expiry = now + 90s). A background thread refreshes
it every 30s and the pin is cleared on exit. vm-tools watch.py treats a live
pin as "busy", so the idle timer cannot fire while a client is connected.

The watcher validates a pin as ``expiry > now`` AND ``boot_id == current
boot_id`` (the ``boot_id`` state row written at VM boot), so vibectl reads
the VM's current ``boot_id`` once when the connection opens and sends it back
with every write — a pin from before a reboot can never keep a machine awake.

Clearing the pin: the pinned ``vm-tools state`` surface has no ``delete-pin``
method, so the pin is removed with ``set-pin --expiry 0 --boot-id <current>``
— an already expired pin (``0 > now`` is false), which the watcher treats
exactly like no pin. :data:`PIN_CLEARED_EXPIRY` is that value.

Expiry representation: epoch seconds as a FLOAT everywhere it leaves this
process — on the wire (``vm-tools state set-pin --expiry`` is ``type=float``)
and in the DB (``SqliteStore.set_pin`` stores ``str(float(expiry))`` over a
REAL column). :func:`pin_expiry` computes whole seconds (an ``int`` is a valid
float), so a pin written at 1798217050 is sent as ``--expiry 1798217050.0``
and cleared with ``--expiry 0.0``. Code and tests parse the flag with
``float()``; the watcher compares ``expiry > now``.

The refresher runs in a daemon thread while ``opencode`` owns the terminal;
its exec calls must stay console-silent. They only go through
``Runner.machine_exec_json`` (no print in this module outside ``--dry-run``),
and the ui module restricts all status/decoration writes to the foreground
thread — the invariant from commit 1f6ffba is preserved unchanged.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator

from .fly import Runner

PIN_TTL_SECONDS = 90
PIN_REFRESH_SECONDS = 30

#: An expiry in the past: how the pin is cleared (see module docstring).
PIN_CLEARED_EXPIRY = 0

BOOT_ID_KEY = "boot_id"


def pin_expiry(now: float | None = None) -> int:
    """The expiry epoch (whole seconds) to write for a pin created ``now``.

    Sent as a float string (``set-pin --expiry <n>.0``); see the module
    docstring for the expiry representation.
    """
    return int(now if now is not None else time.time()) + PIN_TTL_SECONDS


def _store(r: Runner):
    """A schema-checked ``ExecStore`` for ``r`` (lazy: imports ``shared``)."""
    from .state import ExecStore

    return ExecStore(r)


def _write_pin(store, expiry: float, boot_id: str) -> None:
    store.set_pin(expiry, boot_id)


def _remove_pin(store, boot_id: str) -> None:
    store.set_pin(PIN_CLEARED_EXPIRY, boot_id)


def _refresh_loop(
    r: Runner, store, stop: threading.Event, refresh_seconds: int, boot_id: str
) -> None:
    while not stop.is_set():
        if stop.wait(refresh_seconds):
            return
        try:
            _write_pin(store, pin_expiry(), boot_id)
        except Exception as exc:  # best-effort: never kill the connect session
            r.log.event("connect pin refresh error", detail=str(exc))


@contextlib.contextmanager
def connect_pin(
    r: Runner, *, refresh_seconds: int = PIN_REFRESH_SECONDS
) -> Iterator[None]:
    """Hold a freshness pin on the VM for the duration of the connection."""
    if r.cfg.dry_run:
        # print only: show the fly equivalents, start no thread, write nothing
        store = _store(r)
        boot_id = store.get_state(BOOT_ID_KEY) or "<boot-id>"
        _write_pin(store, pin_expiry(), boot_id)
        print(f"[dry-run] (refresh the connect pin every {refresh_seconds}s while connected)")
        try:
            yield
        finally:
            _remove_pin(store, boot_id)
        return

    # Resolve (and cache) the machine id once so the refresher thread does not
    # re-run `fly machine list` every 30s.
    r.cfg.machine_id = r.machine_id()
    r.log.event("connect pin start", ttl=PIN_TTL_SECONDS)
    stop = threading.Event()
    thread: threading.Thread | None = None
    store = None
    boot_id: str | None = None
    try:
        try:
            store = _store(r)
            boot_id = store.get_state(BOOT_ID_KEY)
            if not boot_id:
                raise RuntimeError(
                    "no boot_id in the VM state — the VM image predates `vm-tools state`; "
                    "deploy it"
                )
            _write_pin(store, pin_expiry(), boot_id)
        except Exception as exc:
            # best-effort: a pin failure must never kill the connect session
            r.log.event("connect pin write error", detail=str(exc))
            store = None
        if store is not None and boot_id:
            thread = threading.Thread(
                target=_refresh_loop,
                args=(r, store, stop, refresh_seconds, boot_id),
                daemon=True,
            )
            thread.start()
        yield
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=5)
        if store is not None and boot_id:
            try:
                _remove_pin(store, boot_id)
            except Exception as exc:
                r.log.event("connect pin removal error", detail=str(exc))
        r.log.event("connect pin stop")
