"""ExecStore: the shared StateStore over `fly machine exec --json` + `vm-tools state`.

Contract under test (IMPLEMENTATION-CONTRACT "ExecStore transport"):
every StateStore method maps 1:1 onto ONE `vm-tools state <METHOD> [flags]`
call, the reply envelope is parsed (`exit_code`/`stdout`/`stderr`), the
schema version is verified on connect (never migrated locally), large
values travel through a unique 0600 SFTP upload as the `--file` the CLI
expects, and dry-run reaches nothing.
"""

import argparse
import contextlib
import importlib.util
import inspect
import io
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from shared import CURRENT_SCHEMA_VERSION, StateStore

from vibectl.config import Config
from vibectl.log import ActivityLog
from vibectl.state import LINKS_CHUNK, LINKS_LOOP, ExecStore, StateError, _num

SCHEMA_VERSION = CURRENT_SCHEMA_VERSION

_UPLOAD_RE = re.compile(r"^/tmp/([a-z_]+)_[0-9a-f]{32}\.txt$")
_HEX = "/tmp/<name>_<hex>.txt"


def _envelope(stdout: str, rc: int = 0, stderr: str = "") -> dict:
    return {"exit_code": rc, "stdout": stdout, "stderr": stderr}


class _StoreRunner:
    """Runner stub answering `vm-tools state` calls with canned envelopes."""

    def __init__(self, *, dry_run=False, version=SCHEMA_VERSION, casing="snake"):
        self.cfg = Config(
            app="my-vm", machine_id="m123", port=4096, password="x", dry_run=dry_run
        )
        self.log = ActivityLog("my-vm", enabled=False)
        self.version = version
        self.casing = casing
        self.calls: list[tuple[list[str], dict]] = []
        self.uploads: list[tuple[str, str, str]] = []  # (local, remote, content)
        self.replies: dict[str, object] = {}  # method -> data
        self.exit_codes: dict[str, int] = {}  # method -> remote exit code
        self.raw_stdout: dict[str, str] = {}  # method -> verbatim remote stdout
        self.links: dict[str, list[dict]] = {}  # sid -> links-for rows

    def machine_id(self):
        return "m123"

    def sftp_put(self, local, remote):
        path = Path(local)
        content = path.read_text() if path.is_file() else local
        self.uploads.append((local, remote, content))

    def _env(self, stdout: str, rc: int = 0) -> dict:
        if self.casing == "camel":
            return {"exitCode": rc, "Stdout": stdout, "STDERR": ""}
        return _envelope(stdout, rc)

    def machine_exec_json(self, remote_cmd, *, sensitive=False, timeout=None):
        self.calls.append((list(remote_cmd), {"sensitive": sensitive, "timeout": timeout}))
        if self.cfg.dry_run:
            return {}
        if remote_cmd[0] == "sh":  # links_for_many's on-VM loop
            lines = [
                json.dumps({"ok": True, "data": self.links.get(sid, [])})
                for sid in remote_cmd[4:]
            ]
            return self._env("\n".join(lines) + "\n")
        method = remote_cmd[2]
        if method in self.raw_stdout:
            return self._env(self.raw_stdout[method])
        if method == "schema-version":
            return self._env(json.dumps({"ok": True, "data": {"version": self.version}}))
        rc = self.exit_codes.get(method, 0)
        if rc:
            return self._env(json.dumps({"ok": False, "error": f"{method} boom"}), rc)
        return self._env(json.dumps({"ok": True, "data": self.replies.get(method, {})}))

    def machine_exec(self, *a, **k):
        raise AssertionError("ExecStore must only use machine_exec_json / sftp_put")


def _norm(argv: list[str]) -> list[str]:
    return [_UPLOAD_RE.sub(r"/tmp/\1_<hex>.txt", a) for a in argv]


def _store(**kw):
    r = _StoreRunner(**kw)
    return ExecStore(r), r


# every method -> the exact `vm-tools state` argv it must produce -------------

_S = "vm-tools state "
_CASES = [
    ("get_state", lambda s: s.get_state("opencode_password"),
     _S + "get-state --key opencode_password"),
    ("set_state", lambda s: s.set_state("started_at", "123.5"),
     _S + "set-state --key started_at --value 123.5"),
    ("set_state+boot_id", lambda s: s.set_state("boot_id", "b1", "b0"),
     _S + "set-state --key boot_id --value b1 --boot-id b0"),
    ("get_pin", lambda s: s.get_pin(), _S + "get-pin"),
    ("set_pin", lambda s: s.set_pin(1798217050, "b1"),
     _S + "set-pin --expiry 1798217050.0 --boot-id b1"),
    ("set_pin float", lambda s: s.set_pin(1.25, "b1"),
     _S + "set-pin --expiry 1.25 --boot-id b1"),
    ("get_token", lambda s: s.get_token("owner/repo"), _S + "get-token --repo owner/repo"),
    ("set_token", lambda s: s.set_token("owner/repo", "tok", 1761473000.25),
     _S + "set-token --repo owner/repo --token tok --expires-at 1761473000.25"),
    ("create_work_item", lambda s: s.create_work_item("wi", "the prompt", "o/r", None, "cli", None),
     _S + "create-work-item --id wi --prompt-file /tmp/work_item_prompt_<hex>.txt "
         "--repo o/r --source cli"),
    ("create_work_item full", lambda s: s.create_work_item("wi", "p", "o/r", "main", "session", "ses_s"),
     _S + "create-work-item --id wi --prompt-file /tmp/work_item_prompt_<hex>.txt "
         "--repo o/r --source session --branch main --starter-sid ses_s"),
    ("get_work_item", lambda s: s.get_work_item("wi"), _S + "get-work-item --id wi"),
    ("set_status", lambda s: s.set_status("wi", "succeeded"),
     _S + "set-status --work-item wi --status succeeded"),
    ("list_work_items", lambda s: s.list_work_items(), _S + "list-work-items"),
    ("link_session", lambda s: s.link_session("wi", "ses_w", "worker"),
     _S + "link-session --work-item wi --sid ses_w --role worker"),
    ("links_for", lambda s: s.links_for("ses_w"), _S + "links-for --sid ses_w"),
    ("add_failure", lambda s: s.add_failure("wi", "a note"),
     _S + "add-failure --work-item wi --text a note"),
    ("add_failure long", lambda s: s.add_failure("wi", "line1\nline2"),
     _S + "add-failure --work-item wi --file /tmp/failure_<hex>.txt"),
    ("list_failures", lambda s: s.list_failures(), _S + "list-failures"),
    ("list_failures one", lambda s: s.list_failures("wi"), _S + "list-failures --work-item wi"),
    ("add_run", lambda s: s.add_run(1.5, 2.5, "idle", 0.5, 0.6, "[]"),
     _S + "add-run --started-at 1.5 --stopped-at 2.5 --reason idle --llm-cost 0.5 "
         "--total-cost 0.6 --sessions-json-file /tmp/metric_runs_sessions_<hex>.txt"),
    ("list_runs", lambda s: s.list_runs(), _S + "list-runs"),
    ("put_summary", lambda s: s.put_summary("ses_w", "# summary"),
     _S + "put-summary --sid ses_w --file /tmp/summary_<hex>.txt"),
    ("get_summary", lambda s: s.get_summary("ses_w"), _S + "get-summary --sid ses_w"),
]
_UPLOAD_CONTENT = {  # case -> (uploaded text, remote name)
    "create_work_item": ("the prompt", "/tmp/work_item_prompt_<hex>.txt"),
    "create_work_item full": ("p", "/tmp/work_item_prompt_<hex>.txt"),
    "add_failure long": ("line1\nline2", "/tmp/failure_<hex>.txt"),
    "add_run": ("[]", "/tmp/metric_runs_sessions_<hex>.txt"),
    "put_summary": ("# summary", "/tmp/summary_<hex>.txt"),
}
_SENSITIVE = {"get_state", "set_state", "set_state+boot_id", "get_token", "set_token"}


@pytest.mark.parametrize("name,call,expected", _CASES, ids=[c[0] for c in _CASES])
def test_every_method_is_one_vm_tools_state_call(name, call, expected):
    store, r = _store()
    call(store)
    assert [c[0][2] for c in r.calls][0] == "schema-version"  # checked on connect
    argv, kw = r.calls[-1]
    assert " ".join(_norm(argv)) == expected
    # secret-bearing values never echo/log: the whole call is sensitive
    assert kw["sensitive"] is (name in _SENSITIVE)
    if name in _UPLOAD_CONTENT:
        text, remote = _UPLOAD_CONTENT[name]
        local, uploaded_to, content = r.uploads[-1]
        assert content == text
        assert _norm([uploaded_to])[0] == remote
        assert not Path(local).exists()  # the local temp file is removed
    else:
        assert r.uploads == []


def test_float_flags_are_float_strings_including_whole_seconds():
    assert _num(1798217050) == "1798217050.0"
    assert _num(0) == "0.0"
    assert _num(1761473000.123456) == "1761473000.123456"


# --- interface parity ----------------------------------------------------------


def test_exec_store_satisfies_the_shared_state_store_signatures():
    assert issubclass(ExecStore, StateStore)
    abstract = {
        name: inspect.signature(getattr(StateStore, name))
        for name in StateStore.__abstractmethods__
    }
    assert len(abstract) == 19
    for name, iface in abstract.items():
        impl = inspect.signature(getattr(ExecStore, name))
        assert list(impl.parameters) == list(iface.parameters), name
        for pname, p in iface.parameters.items():
            q = impl.parameters[pname]
            assert q.default == p.default, (name, pname)
            assert q.kind == p.kind, (name, pname)


# --- schema check on connect --------------------------------------------------


def test_schema_is_checked_on_connect_and_never_migrated():
    store, r = _store()
    assert store.schema_version() == SCHEMA_VERSION
    assert [c[0] for c in r.calls] == [["vm-tools", "state", "schema-version"]] * 2
    assert not any("migrate" in c[0] for c in r.calls)  # vibectl never migrates


def test_schema_mismatch_refuses_to_operate():
    for version in (SCHEMA_VERSION - 1, SCHEMA_VERSION + 1, 0):
        with pytest.raises(StateError) as excinfo:
            _store(version=version)
        message = str(excinfo.value)
        assert f"version {version!r}" in message
        assert f"expects {SCHEMA_VERSION}" in message
        assert "never migrates" in message  # no local migration, ever


def test_schema_reply_without_a_version_is_an_error():
    r = _StoreRunner()
    r.raw_stdout["schema-version"] = json.dumps({"ok": True, "data": {}})
    with pytest.raises(StateError, match="no version"):
        ExecStore(r)


# --- reply parsing ------------------------------------------------------------


def test_get_state_unwraps_the_value():
    store, r = _store()
    r.replies["get-state"] = {"value": "s3cret"}
    assert store.get_state("opencode_password") == "s3cret"
    r.replies["get-state"] = {"value": None}
    assert store.get_state("nope") is None


def test_getters_return_none_for_a_null_reply():
    store, r = _store()
    r.replies.update({"get-pin": None, "get-token": None, "get-work-item": None, "get-summary": None})
    assert store.get_pin() is None
    assert store.get_token("o/r") is None
    assert store.get_work_item("wi") is None
    assert store.get_summary("ses_w") is None


def test_get_summary_unwraps_the_content():
    store, r = _store()
    r.replies["get-summary"] = {"content": "# did the thing"}
    assert store.get_summary("ses_w") == "# did the thing"


def test_lists_return_the_rows_and_setters_return_the_row_or_empty():
    store, r = _store()
    rows = [{"id": "wi", "status": "pending"}, {"id": "wi2"}, "junk", None]
    r.replies["list-work-items"] = rows
    assert store.list_work_items() == rows[:2]
    r.replies["list-work-items"] = None
    assert store.list_work_items() == []
    assert store.link_session("wi", "ses_w", "worker") == {}
    r.replies["set-status"] = {"id": "wi", "status": "succeeded"}
    assert store.set_status("wi", "succeeded") == {"id": "wi", "status": "succeeded"}
    r.replies["add-run"] = {"id": 7}
    assert store.add_run(1.0, 2.0, "idle", 0.0, 0.0, "[]") == {"id": 7}


def test_envelope_key_casing_is_tolerated():
    store, r = _store(casing="camel")
    r.replies["get-pin"] = {"expiry": 1798217050.0, "boot_id": "b1"}
    assert store.get_pin() == {"expiry": 1798217050.0, "boot_id": "b1"}


def test_remote_ok_false_raises_state_error_naming_the_method():
    store, r = _store()
    r.exit_codes["set-pin"] = 1
    with pytest.raises(StateError) as excinfo:
        store.set_pin(1.0, "b1")
    assert str(excinfo.value) == "vm-tools state set-pin: set-pin boom"
    assert excinfo.value.method == "set-pin"


def test_unreadable_or_malformed_replies_are_state_errors():
    store, r = _store()
    r.raw_stdout["list-runs"] = "not json at all"
    with pytest.raises(StateError, match="unreadable reply"):
        store.list_runs()
    r.raw_stdout["list-runs"] = json.dumps({"data": []})  # no "ok"
    with pytest.raises(StateError, match="malformed reply"):
        store.list_runs()


def test_the_last_json_line_wins_when_other_output_precedes_it():
    store, r = _store()
    r.raw_stdout["list-runs"] = 'warning: something\n{"ok": true, "data": [{"id": 1}]}\n'
    assert store.list_runs() == [{"id": 1}]


# --- dry-run ------------------------------------------------------------------


def test_dry_run_reaches_nothing_and_skips_the_schema_check():
    store, r = _store(dry_run=True)
    assert r.calls == []  # no schema-version check in --dry-run
    assert store.get_state("opencode_password") is None
    assert store.set_pin(5.0, "b1") == {}
    assert store.add_failure("wi", "multi\nline") == {}
    assert [c[0][2] for c in r.calls] == ["get-state", "set-pin", "add-failure"]
    local, remote, content = r.uploads[-1]
    assert local == "<failure>" and content == "<failure>"  # placeholder, no file
    assert _norm([remote])[0] == "/tmp/failure_<hex>.txt"


# --- links_for_many: one exec per chunk of sids -------------------------------


def test_links_for_many_chunks_sids_into_one_loop_exec_each():
    store, r = _store()
    sids = [f"ses_{i:03d}" for i in range(LINKS_CHUNK + 5)]
    r.links["ses_007"] = [{"work_item_id": "wi", "session_id": "ses_007", "role": "worker"}]
    out = store.links_for_many(sids)
    assert out == {"ses_007": [{"work_item_id": "wi", "session_id": "ses_007", "role": "worker"}]}
    loop_calls = [c for c in r.calls if c[0][0] == "sh"]
    assert len(loop_calls) == 2  # 45 sids -> 40 + 5
    argv, kw = loop_calls[0]
    assert argv[0:4] == ["sh", "-c", LINKS_LOOP, "sh"]
    assert argv[4:] == sids[:LINKS_CHUNK]
    assert loop_calls[1][0][4:] == sids[LINKS_CHUNK:]
    assert all(kw["timeout"] >= 30 for _, kw in loop_calls)
    # the loop only ever invokes the pinned `links-for` method on the VM
    assert 'vm-tools state links-for --sid "$s"' in LINKS_LOOP
    assert store.links_for_many([]) == {} and len(r.calls) == 3


def test_links_for_many_matches_by_session_id_not_line_order():
    store, r = _store()
    r.links["ses_b"] = [{"work_item_id": "wi", "session_id": "ses_b", "role": "starter"}]
    r.links["ses_a"] = [{"work_item_id": "wi2", "session_id": "ses_a", "role": "worker"}]
    out = store.links_for_many(["ses_a", "ses_b"])
    assert {sid: [r["work_item_id"] for r in rows] for sid, rows in out.items()} == {
        "ses_a": ["wi2"], "ses_b": ["wi"],
    }


def test_links_for_many_tolerates_a_missing_reply_not():
    # a sid with NO links is fine (empty list); a chunk that printed fewer
    # reply lines than sids is a transport error, never silently dropped
    store, r = _store()
    assert store.links_for_many(["ses_a", "ses_b"]) == {}

    class _Short(_StoreRunner):
        def machine_exec_json(self, remote_cmd, **kw):
            env = super().machine_exec_json(remote_cmd, **kw)
            if remote_cmd[0] == "sh":
                env["stdout"] = env["stdout"].splitlines()[0] + "\n"  # one reply short
            return env

    with pytest.raises(StateError, match="1 of 2 replies missing"):
        ExecStore(_Short()).links_for_many(["ses_a", "ses_b"])


# --- cross-agent contract: the real `vm-tools state` parser accepts our argv ---

_VM_TOOLS_STATE = (
    Path(__file__).resolve().parents[2] / "vm-tools" / "src" / "vm_tools" / "state.py"
)


def _vm_tools_state():
    if not _VM_TOOLS_STATE.exists():
        pytest.skip("vm-tools checkout not beside vibectl")
    spec = importlib.util.spec_from_file_location("_vm_tools_state_contract", _VM_TOOLS_STATE)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves string annotations through sys.modules[cls.__module__]
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def test_every_exec_store_argv_is_accepted_by_the_vm_tools_state_cli():
    vm = _vm_tools_state()
    parser = vm.build_parser()
    names = {m.name for m in vm.METHODS}
    store, r = _store()
    used = set()
    for name, call, _ in _CASES:
        call(store)
        argv = r.calls[-1][0]
        assert argv[0:2] == ["vm-tools", "state"]
        method = argv[2]
        assert method in names, method
        args = parser.parse_args(argv[2:])  # UsageError on any flag mismatch
        assert args.method == method
        used.add(method)
    # `migrate` is the ONE pinned method ExecStore never calls: migrations
    # run at VM boot (entrypoint.sh) and vibectl refuses to migrate remotely.
    assert used | {"schema-version", "links-for"} == names - {"migrate"}
    assert "migrate" in names


def test_vm_tools_state_rejects_any_status_but_succeeded():
    # vibectl's set_status is a pass-through: the VM owns the rule that only
    # the positive marker is ever stored (failed is derived, never stored).
    vm = _vm_tools_state()
    with pytest.raises(ValueError):
        vm._set_status(argparse.Namespace(status="failed", work_item="wi"), None)


# --- integration: ExecStore over the REAL vm-tools state CLI on a real DB ----


class _LocalVMRunner:
    """Executes the real ``vm-tools state`` argv in-process, like the VM would.

    ``machine_exec_json`` runs ``vm_tools.state.run`` against the real
    ``SqliteStore`` (a real SQLite file under ``$VM_STATE_DIR``) and returns
    the same envelope ``fly machine exec --json`` would.
    """

    cfg = Config(app="my-vm", machine_id="m123", port=4096, password="x", dry_run=False)

    def machine_id(self):
        return "m123"

    def machine_exec_json(self, remote_cmd, *, sensitive=False, timeout=None):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = _vm_tools_state().run(remote_cmd[2:])
        return {"exit_code": code, "stdout": buffer.getvalue(), "stderr": ""}

    def sftp_put(self, local, remote):
        shutil.copyfile(local, remote)


def test_exec_store_refuses_version_0_and_3_and_accepts_2(tmp_path, monkeypatch):
    """Plan §2 over the real CLI + DB: refuse 0 and 3, accept 2, never migrate.

    The VM's ``schema-version`` is a pure read, so an UNMIGRATED VM (no boot
    migration yet) reports 0 — the refusal actually triggers instead of being
    silently answered with the expected version by a lazy migration.
    """
    monkeypatch.setenv("VM_STATE_DIR", str(tmp_path))
    runner = _LocalVMRunner()

    with pytest.raises(StateError) as excinfo:  # version 0: never migrated
        ExecStore(runner)
    assert "version 0" in str(excinfo.value)
    assert "never migrates" in str(excinfo.value)
    if (tmp_path / "state.db").exists():
        with contextlib.closing(sqlite3.connect(tmp_path / "state.db")) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "schema_version" not in tables  # the refused connect migrated nothing

    # the boot migration (entrypoint.sh) brings the VM to the expected version
    runner.machine_exec_json(["vm-tools", "state", "migrate"])
    store = ExecStore(runner)  # version 2: accepted
    assert store.schema_version() == SCHEMA_VERSION
    assert store.get_work_item("nope") is None  # and the store works

    with contextlib.closing(
        sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    ) as conn:
        conn.execute("UPDATE schema_version SET version = 3")
    with pytest.raises(StateError) as excinfo:  # version 3: newer than this vibectl
        ExecStore(runner)
    assert "version 3" in str(excinfo.value)
