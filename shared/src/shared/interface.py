"""Datastore-independent interface for VM state (plan §2).

Two implementations satisfy it: ``SqliteStore`` (on the VM) and ``ExecStore``
(in vibectl, remote). Dicts use the plan §4 column names; timestamps are
``time.time()`` floats. ``get_*`` methods return ``None`` when the row is
absent; setters return ``{}`` unless they have a row to hand back.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class StateStore(ABC):
    """Domain methods over the VM's state. Implementations must not log or print."""

    # --- single values, connect pin, tokens ---------------------------------

    @abstractmethod
    def get_state(self, key: str) -> str | None:
        """Value stored under ``key`` (e.g. ``opencode_password``), or ``None``."""

    @abstractmethod
    def set_state(self, key: str, value: str, boot_id: str | None = None) -> dict:
        """Upsert ``key``; ``boot_id`` tags the row with the current boot when given."""

    @abstractmethod
    def get_pin(self) -> dict | None:
        """The connect pin as ``{"expiry": float, "boot_id": str}``, or ``None``."""

    @abstractmethod
    def set_pin(self, expiry: float, boot_id: str) -> dict:
        """Store the connect pin (expiry epoch seconds + the boot that wrote it)."""

    @abstractmethod
    def get_token(self, repo: str) -> dict | None:
        """``{"token": str, "expires_at": float}`` for ``repo``, or ``None``.

        Expiry is the caller's concern: an expired row is still returned.
        """

    @abstractmethod
    def set_token(self, repo: str, token: str, expires_at: float) -> dict:
        """Upsert the repo-scoped GitHub App token."""

    # --- work items and session links ---------------------------------------

    @abstractmethod
    def create_work_item(
        self,
        id: str,
        prompt: str,
        repo: str,
        branch: str | None,
        source: str,
        starter_session_id: str | None,
    ) -> dict:
        """Insert a work item with status ``pending`` and return its row."""

    @abstractmethod
    def get_work_item(self, id: str) -> dict | None:
        """The work item row, or ``None``."""

    @abstractmethod
    def set_status(self, id: str, status: str) -> dict:
        """Store the status marker and return the updated row.

        Raises ``KeyError`` for an unknown work item.
        """

    @abstractmethod
    def list_work_items(self) -> list[dict]:
        """All work items, oldest first."""

    @abstractmethod
    def link_session(self, id: str, sid: str, role: str) -> dict:
        """Link session ``sid`` to work item ``id`` with ``role`` (worker/starter).

        Idempotent; raises ``KeyError`` for an unknown work item.
        """

    @abstractmethod
    def links_for(self, sid: str) -> list[dict]:
        """Explicit links involving session ``sid``."""

    # --- failure notes -----------------------------------------------------

    @abstractmethod
    def add_failure(self, id: str, description: str) -> dict:
        """Add a free-text failure note to work item ``id``; return the row.

        Raises ``KeyError`` for an unknown work item.
        """

    @abstractmethod
    def list_failures(self, id: str | None = None) -> list[dict]:
        """Failure notes for work item ``id``, or all of them when ``None``."""

    # --- metrics and summaries ---------------------------------------------

    @abstractmethod
    def add_run(
        self,
        started_at: float,
        stopped_at: float,
        reason: str,
        llm_cost_usd: float,
        total_cost_usd: float,
        sessions_json: str,
    ) -> dict:
        """Record one VM run; return ``{"id": int}``."""

    @abstractmethod
    def list_runs(self) -> list[dict]:
        """All recorded runs, oldest first."""

    @abstractmethod
    def put_summary(self, sid: str, content: str) -> dict:
        """Upsert the task summary of session ``sid``."""

    @abstractmethod
    def get_summary(self, sid: str) -> str | None:
        """Summary text of session ``sid``, or ``None``."""

    # --- schema -------------------------------------------------------------

    @abstractmethod
    def schema_version(self) -> int:
        """Current schema version (``0`` when the DB has not been migrated)."""
