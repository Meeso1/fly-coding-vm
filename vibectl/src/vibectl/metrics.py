"""Show per-VM-run LLM cost recorded by the watcher in the VM's state DB."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from . import ui
from .fly import Runner


def _fmt_ts(value: object) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(  # type: ignore[arg-type]
            "%Y-%m-%d %H:%M:%S UTC"
        )
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def _fmt_cost(value: object) -> str:
    try:
        return f"${float(value):.4f}"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "$0.0000"


def _sessions(rec: dict) -> list[dict]:
    """The run's per-session rows (``metric_runs.sessions_json``)."""
    raw = rec.get("sessions_json")
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, dict)]
    try:
        rows = json.loads(raw) if raw else []
    except (TypeError, json.JSONDecodeError):
        return []
    return [s for s in rows if isinstance(s, dict)] if isinstance(rows, list) else []


def show_metrics(r: Runner) -> None:
    """Print each past VM run from the state DB (``vm-tools state list-runs``).

    The rows come through :class:`vibectl.state.ExecStore` — one
    ``metric_runs`` row per VM run, written by the watcher right before it
    stopped the machine. The old ``/data/state/metrics.jsonl`` file is no
    longer read (it was backfilled into the DB at boot).
    """
    from .state import ExecStore  # lazy: imports the `shared` package

    records = ExecStore(r).list_runs()
    if r.cfg.dry_run:
        return  # machine_exec_json already printed the fly equivalent
    ui.settle()
    if not records:
        print("(no VM runs recorded yet)")
        return
    for rec in records:
        print(
            f"run #{rec.get('id', '?')} {_fmt_ts(rec.get('started_at'))} -> "
            f"{_fmt_ts(rec.get('stopped_at'))}  reason={rec.get('reason', '?')}  "
            f"llm_cost_usd={_fmt_cost(rec.get('llm_cost_usd'))}  "
            f"total_cost_usd={_fmt_cost(rec.get('total_cost_usd'))}"
        )
        for s in _sessions(rec):
            print(
                f"    {s.get('id', '')}  {_fmt_cost(s.get('cost'))}  {s.get('title', '')}"
            )
