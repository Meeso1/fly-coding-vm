"""``ExecStore``: the shared ``StateStore`` interface, reached from the local
machine through ``fly machine exec --json`` + the ``vm-tools state`` CLI.

The VM's state database (``$VM_STATE_DIR/state.db``) is only ever opened by
``vm-tools`` ON the VM (its ``SqliteStore``). ``vibectl`` never touches
SQLite itself: every :class:`shared.StateStore` method maps 1:1 onto ONE
``vm-tools state <METHOD> [flags]`` call, run on the VM through
:meth:`vibectl.fly.Runner.machine_exec_json`, whose envelope carries the
remote ``stdout`` — exactly one JSON line, ``{"ok": true, "data": ...}`` or
``{"ok": false, "error": "<brief>"}`` (remote exit 0 / 1). The central
:meth:`ExecStore._call` turns both into :class:`StateError` and returns
``data`` on success.

On construction the remote schema version is compared with
``shared.CURRENT_SCHEMA_VERSION`` and a mismatch raises :class:`StateError`:
vibectl refuses to operate against an unknown schema and NEVER migrates the
VM's database itself (migrations run at VM boot).

Values that can be large (a work item prompt, a summary, the per-run
session list) do not fit the Machines API exec request (16 KiB), so they are
uploaded with :meth:`vibectl.fly.Runner.sftp_put` to a unique ``0600`` file
on the VM and handed over as the ``--file`` path the ``vm-tools state`` CLI
expects — the same transport ``vibectl work`` uses for the prompt.

Connect pin: there is NO ``delete-pin`` method in the pinned surface, so a
pin is cleared with ``set-pin --expiry 0 --boot-id <current>`` — an already
expired pin (the watcher requires ``expiry > now``). ``vibectl pin.py`` uses
that convention on exit.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import uuid
from collections.abc import Iterable
from typing import Any

from shared import CURRENT_SCHEMA_VERSION, StateStore

from .config import ConfigError
from .fly import Runner, envelope_field
from .result import CommandError

STATE_CLI = "vm-tools"
REMOTE_TMP_DIR = "/tmp"

#: Sessions per ``links_for_many`` exec: the request body must stay under the
#: 16 KiB exec limit and one ``vm-tools`` start-up (~0.1-0.3 s) per sid must
#: fit the exec timeout.
LINKS_CHUNK = 40

# `sh -c SCRIPT sh <sid>...` -> "$@" are the sids. `exit 0` keeps ONE failed
# call from failing the whole chunk: every reply line is judged on its own.
LINKS_LOOP = 'for s in "$@"; do vm-tools state links-for --sid "$s"; done; exit 0'


class StateError(ConfigError):
    """A ``vm-tools state`` call did not succeed.

    Raised for ``{"ok": false, "error": ...}`` replies, non-zero remote exit
    codes, unreadable output and a schema-version mismatch. ``str(exc)`` is
    the brief remote error, prefixed with the method. ``cli.main`` renders it
    through its ``ConfigError`` handler (``error: <message>``, exit code 2);
    the background connect-pin refresher only logs it.
    """

    def __init__(self, message: str, *, method: str | None = None) -> None:
        super().__init__(message)
        self.method = method


def _reply(envelope: dict, method: str) -> dict:
    """The ``{"ok": ...}`` object from the envelope's ``stdout`` (its last JSON line)."""
    out = str(envelope_field(envelope, "stdout") or "")
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise StateError(
        f"vm-tools state {method}: unreadable reply (no JSON line on stdout)",
        method=method,
    )


def _num(value: float) -> str:
    """A float flag value (full precision, e.g. ``1761473000.123456``).

    Every float flag of the ``vm-tools state`` surface (``--expiry``,
    ``--expires-at``, ``--started-at``, ``--stopped-at``, ``--llm-cost``,
    ``--total-cost``) is ``type=float`` there and lands in a REAL column, so
    they all travel as float strings — including whole-second values, which
    are sent as ``1798217050.0`` (never as an int string), one representation
    for every one of them.
    """
    return repr(float(value))


class ExecStore(StateStore):
    """:class:`shared.StateStore` implemented over ``fly machine exec --json``.

    ``runner`` is the command's :class:`~vibectl.fly.Runner` (its machine id
    is resolved once and reused). ``check_schema=False`` skips the
    construction-time ``schema-version`` check (the check is always skipped
    in ``--dry-run``, where nothing reaches the VM).
    """

    def __init__(self, runner: Runner, *, check_schema: bool = True) -> None:
        self._runner = runner
        if check_schema and not runner.cfg.dry_run:
            version = self.schema_version()
            if version != CURRENT_SCHEMA_VERSION:
                raise StateError(
                    f"the VM's state schema is version {version!r} but this vibectl "
                    f"expects {CURRENT_SCHEMA_VERSION} — deploy the updated VM image "
                    "(or update vibectl); vibectl never migrates the VM's database itself"
                )

    # --- transport -----------------------------------------------------------

    def _call(
        self,
        method: str,
        *flags: str,
        sensitive: bool = False,
        timeout: int | None = None,
    ) -> Any:
        """Run ``vm-tools state <method> <flags>`` and return its ``data``.

        The envelope's ``stdout`` holds the ``{"ok": ...}`` object. A remote
        ``{"ok": false, "error": ...}`` reply (remote exit 1) and any other
        non-zero exit raise :class:`StateError` carrying the brief error. In
        ``--dry-run`` the fly equivalent is printed and ``None`` is returned.
        """
        cmd = [STATE_CLI, "state", method, *flags]
        try:
            envelope = self._runner.machine_exec_json(
                cmd, sensitive=sensitive, timeout=timeout
            )
        except CommandError as exc:
            raise StateError(
                f"vm-tools state {method}: {exc.failure.summary}", method=method
            ) from exc
        if self._runner.cfg.dry_run:
            return None
        reply = _reply(envelope, method)
        ok = reply.get("ok")
        if ok is False:
            raise StateError(
                f"vm-tools state {method}: {reply.get('error') or 'unknown error'}",
                method=method,
            )
        if ok is not True:
            raise StateError(
                f"vm-tools state {method}: malformed reply (no 'ok' field)", method=method
            )
        return reply.get("data")

    def _upload(self, content: str, *, prefix: str) -> str:
        """Write ``content`` to a unique ``0600`` file on the VM; return its path.

        Uses SFTP (the exec request is limited to 16 KiB). The remote name is
        unique per call because ``fly ssh sftp put`` never overwrites.
        """
        remote = f"{REMOTE_TMP_DIR}/{prefix}_{uuid.uuid4().hex}.txt"
        if self._runner.cfg.dry_run:
            self._runner.sftp_put(f"<{prefix}>", remote)
            return remote
        fd, local = tempfile.mkstemp(prefix=f"vibectl-{prefix}-", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            self._runner.sftp_put(local, remote)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(local)
        return remote

    def links_for_many(
        self, sids: Iterable[str], *, chunk: int = LINKS_CHUNK
    ) -> dict[str, list[dict]]:
        """Explicit links for many sessions with ONE exec per chunk of sids.

        The pinned ``vm-tools state`` surface offers only ``links-for --sid S``
        (one session per call) while a listing has one session per row, so
        calling it once per session would cost one fly round trip EACH. This
        runs a tiny ``sh`` loop ON THE VM that invokes that very method once
        per sid and prints the usual one reply line each — N sessions cost one
        round trip per :data:`LINKS_CHUNK` sids instead of one per session.
        Replies are matched by the ``session_id`` inside every link row,
        never by line position. A reply that is itself ``{"ok": false}`` just
        yields no links for that session; a chunk that produced fewer reply
        lines than sids is an error.
        """
        out: dict[str, list[dict]] = {}
        ordered = [str(s) for s in sids if s]
        for start in range(0, len(ordered), chunk):
            batch = ordered[start : start + chunk]
            cmd = ["sh", "-c", LINKS_LOOP, "sh", *batch]
            try:
                envelope = self._runner.machine_exec_json(
                    cmd, timeout=max(30, 2 * len(batch))
                )
            except CommandError as exc:
                raise StateError(
                    f"vm-tools state links-for: {exc.failure.summary}",
                    method="links-for",
                ) from exc
            if self._runner.cfg.dry_run:
                continue
            lines = [
                line.strip()
                for line in str(envelope_field(envelope, "stdout") or "").splitlines()
                if line.strip()
            ]
            for line in lines:
                try:
                    reply = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(reply, dict) or reply.get("ok") is not True:
                    continue
                for link in reply.get("data") or []:
                    if isinstance(link, dict) and link.get("session_id"):
                        out.setdefault(str(link["session_id"]), []).append(link)
            if len(lines) < len(batch):
                last_err = ""
                for err_line in str(envelope_field(envelope, "stderr") or "").splitlines():
                    if err_line.strip():
                        last_err = err_line.strip()
                raise StateError(
                    f"vm-tools state links-for: {len(batch) - len(lines)} of "
                    f"{len(batch)} replies missing"
                    + (f" ({last_err})" if last_err else ""),
                    method="links-for",
                )
        return out

    # --- schema --------------------------------------------------------------

    def schema_version(self) -> int:
        data = self._call("schema-version")
        version = (data or {}).get("version") if isinstance(data, dict) else None
        if version is None:
            raise StateError(
                "vm-tools state schema-version: no version in the reply",
                method="schema-version",
            )
        return int(version)

    # --- single values -------------------------------------------------------

    def get_state(self, key: str) -> str | None:
        # sensitive: a state value can be a secret (opencode_password) that
        # redaction does not know, so the reply is never logged or echoed.
        data = self._call("get-state", "--key", key, sensitive=True)
        if not isinstance(data, dict):
            return None
        value = data.get("value")
        return None if value is None else str(value)

    def set_state(self, key: str, value: str, boot_id: str | None = None) -> dict:
        # sensitive: the value travels in argv and may be a secret.
        flags = ["--key", key, "--value", value]
        if boot_id is not None:
            flags += ["--boot-id", boot_id]
        data = self._call("set-state", *flags, sensitive=True)
        return data if isinstance(data, dict) else {}

    # --- connect pin ---------------------------------------------------------

    def get_pin(self) -> dict | None:
        data = self._call("get-pin")
        return data if isinstance(data, dict) else None

    def set_pin(self, expiry: float, boot_id: str) -> dict:
        """Write the connect pin (``{"expiry": E, "boot_id": B}``).

        The watcher validates ``expiry > now`` AND ``boot_id == current boot
        id``, so callers MUST send the VM's current ``boot_id`` state value.
        Clearing: there is no ``delete-pin`` method, so ``set_pin(0, boot_id)``
        (any ``expiry`` in the past) is how the pin is removed.
        """
        data = self._call("set-pin", "--expiry", _num(expiry), "--boot-id", boot_id)
        return data if isinstance(data, dict) else {}

    # --- tokens --------------------------------------------------------------

    def get_token(self, repo: str) -> dict | None:
        data = self._call("get-token", "--repo", repo, sensitive=True)
        return data if isinstance(data, dict) else None

    def set_token(self, repo: str, token: str, expires_at: float) -> dict:
        data = self._call(
            "set-token", "--repo", repo, "--token", token,
            "--expires-at", _num(expires_at), sensitive=True,
        )
        return data if isinstance(data, dict) else {}

    # --- work items ----------------------------------------------------------

    def create_work_item(
        self,
        id: str,
        prompt: str,
        repo: str,
        branch: str | None,
        source: str,
        starter_session_id: str | None,
    ) -> dict:
        prompt_file = self._upload(prompt, prefix="work_item_prompt")
        flags = ["--id", id, "--prompt-file", prompt_file, "--repo", repo, "--source", source]
        if branch is not None:
            flags += ["--branch", branch]
        if starter_session_id is not None:
            flags += ["--starter-sid", starter_session_id]
        data = self._call("create-work-item", *flags)
        return data if isinstance(data, dict) else {}

    def get_work_item(self, id: str) -> dict | None:
        data = self._call("get-work-item", "--id", id)
        return data if isinstance(data, dict) else None

    def set_status(self, id: str, status: str) -> dict:
        data = self._call("set-status", "--work-item", id, "--status", status)
        return data if isinstance(data, dict) else {}

    def list_work_items(self) -> list[dict]:
        data = self._call("list-work-items")
        return [row for row in data or [] if isinstance(row, dict)]

    def link_session(self, id: str, sid: str, role: str) -> dict:
        data = self._call("link-session", "--work-item", id, "--sid", sid, "--role", role)
        return data if isinstance(data, dict) else {}

    def links_for(self, sid: str) -> list[dict]:
        data = self._call("links-for", "--sid", sid)
        return [row for row in data or [] if isinstance(row, dict)]

    # --- failure notes -------------------------------------------------------

    def add_failure(self, id: str, description: str) -> dict:
        # Long or multi-line notes go through a file: the exec request is
        # limited to 16 KiB and the note may be a stack trace / tool output.
        if "\n" in description or len(description) > 4000:
            flags = ["--work-item", id, "--file", self._upload(description, prefix="failure")]
        else:
            flags = ["--work-item", id, "--text", description]
        data = self._call("add-failure", *flags)
        return data if isinstance(data, dict) else {}

    def list_failures(self, id: str | None = None) -> list[dict]:
        flags = [] if id is None else ["--work-item", id]
        data = self._call("list-failures", *flags)
        return [row for row in data or [] if isinstance(row, dict)]

    # --- metrics -------------------------------------------------------------

    def add_run(
        self,
        started_at: float,
        stopped_at: float,
        reason: str,
        llm_cost_usd: float,
        total_cost_usd: float,
        sessions_json: str,
    ) -> dict:
        sessions_file = self._upload(sessions_json, prefix="metric_runs_sessions")
        data = self._call(
            "add-run",
            "--started-at", _num(started_at),
            "--stopped-at", _num(stopped_at),
            "--reason", reason,
            "--llm-cost", _num(llm_cost_usd),
            "--total-cost", _num(total_cost_usd),
            "--sessions-json-file", sessions_file,
        )
        return data if isinstance(data, dict) else {}

    def list_runs(self) -> list[dict]:
        data = self._call("list-runs")
        return [row for row in data or [] if isinstance(row, dict)]

    # --- summaries -----------------------------------------------------------

    def put_summary(self, sid: str, content: str) -> dict:
        data = self._call(
            "put-summary", "--sid", sid, "--file", self._upload(content, prefix="summary")
        )
        return data if isinstance(data, dict) else {}

    def get_summary(self, sid: str) -> str | None:
        data = self._call("get-summary", "--sid", sid)
        if not isinstance(data, dict):
            return None
        content = data.get("content")
        return None if content is None else str(content)


__all__ = ["ExecStore", "StateError", "LINKS_CHUNK", "LINKS_LOOP", "STATE_CLI"]
