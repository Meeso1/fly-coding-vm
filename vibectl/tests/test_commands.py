"""Phase-2 structured commands: status/config/events, renderers, guards."""

import argparse
import json
import shutil
import contextlib

import pytest

from vibectl import cli, commands, ui
from vibectl.adapters import FlyAdapter
from vibectl.config import Config
from vibectl.fly import CommandResult, Runner, invoke as fly_invoke
from vibectl.log import ActivityLog
from vibectl.result import ErrorKind, Failure


def _machine(**over):
    m = {
        "id": "8edd222b1e7968",
        "name": "cold-dawn-7673",
        "state": "started",
        "region": "iad",
        "image_ref": {
            "registry": "registry-1.fly.io",
            "repository": "fly-coding-vm",
            "tag": "deployment-01HV0",
        },
        "private_ip": "fdaa:1:2:3:4:5:6:7",
        "created_at": "2026-11-01T10:00:00Z",
        "updated_at": "2026-11-14T09:30:00Z",
        "host_status": "ok",
        "cordoned": False,
        "config": {
            "env": {"FLY_PROCESS_GROUP": "app"},
            "guest": {"cpu_kind": "shared", "cpus": 2, "memory_mb": 1024},
            "mounts": [
                {"path": "/data", "size_gb": 5, "volume": "vol_1234", "encrypted": True}
            ],
            "restart": {"policy": "always"},
        },
        "events": [
            {
                "type": "start",
                "status": "started",
                "source": "user",
                "timestamp": 1761825600000,
                "request": {
                    "exit_event": {
                        "exit_code": 0,
                        "requested_stop": False,
                        "oom_killed": False,
                    }
                },
            }
        ],
    }
    m.update(over)
    return m


def _events_machine():
    m = _machine()
    m["events"] = [
        {
            "type": "start",
            "status": "started",
            "source": "user",
            "timestamp": 1761825600000,
            "request": {},
        },
        {
            "type": "stop",
            "status": "stopped",
            "source": "user",
            "timestamp": 1761829200000,
            "request": {
                "exit_event": {
                    "exit_code": 0,
                    "requested_stop": True,
                    "oom_killed": False,
                }
            },
        },
        {
            "type": "start",
            "status": "starting",
            "source": "flyctl",
            "timestamp": 1761832800000,
            "request": {},
        },
    ]
    return m


def _runner(monkeypatch, machines, *, dry_run=False, machine_id=None):
    payload = json.dumps(machines)

    class R:
        returncode = 0
        stdout = payload
        stderr = ""

    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: R())
    log = ActivityLog("my-vm", dry_run=dry_run)
    cfg = Config(
        app="my-vm", machine_id=machine_id, port=4096, password="x", dry_run=dry_run
    )
    return Runner(cfg, log=log)


def _ns(**kw):
    base = dict(
        watcher=False, lines=100, json=False, event_range=None, cmd=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


# --- status: ONE line, state -> color mapping ---------------------------------


def test_status_on_when_started_host_ok(capsys, monkeypatch):
    commands.cmd_status(_ns(), _runner(monkeypatch, [_machine()]))
    out = capsys.readouterr().out
    assert out == "my-vm (cold-dawn-7673 8edd222b1e7968): on\n"
    assert "\x1b" not in out  # byte-clean under capsys (plain mode)
    assert "event" not in out.lower()  # NO event tail


def test_status_off_when_stopped(capsys, monkeypatch):
    commands.cmd_status(_ns(), _runner(monkeypatch, [_machine(state="stopped")]))
    assert capsys.readouterr().out.endswith(": off\n")


def test_status_degraded_variants(capsys, monkeypatch):
    commands.cmd_status(_ns(), _runner(monkeypatch, [_machine(state="starting")]))
    assert capsys.readouterr().out.endswith(": starting\n")

    commands.cmd_status(
        _ns(), _runner(monkeypatch, [_machine(host_status="err")])
    )
    assert capsys.readouterr().out.endswith(": host unreachable\n")

    commands.cmd_status(_ns(), _runner(monkeypatch, [_machine(cordoned=True)]))
    assert capsys.readouterr().out.endswith(": cordoned\n")


def test_status_missing_when_destroyed_or_not_found(capsys, monkeypatch):
    commands.cmd_status(_ns(), _runner(monkeypatch, [_machine(state="destroyed")]))
    assert capsys.readouterr().out == "my-vm (-): missing\n"

    # empty machine list -> MACHINE_NOT_FOUND -> same gray missing line
    commands.cmd_status(_ns(), _runner(monkeypatch, []))
    assert capsys.readouterr().out == "my-vm (-): missing\n"


def test_status_color_mapping_styles():
    def m(**kw):
        return type("M", (), {**_machine(**kw)})()

    assert commands._state_label(m()) == ("on", "green")
    assert commands._state_label(m(state="stopped")) == ("off", "red")
    assert commands._state_label(m(state="starting"))[1] == "yellow"
    assert commands._state_label(m(state="destroyed")) == ("missing", "grey50")


def test_status_json(capsys, monkeypatch):
    commands.cmd_status(_ns(json=True), _runner(monkeypatch, [_machine()]))
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "on" and payload["id"] == "8edd222b1e7968"


def test_status_real_error_is_not_missing(monkeypatch):
    # not authenticated -> APP-level? no: rc!=0 with auth stderr -> a real
    # CommandError (NOT the gray missing line)
    class R:
        returncode = 1
        stdout = ""
        stderr = "Error: you are not logged in"

    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: R())
    from vibectl.errors import CommandError

    r = Runner(
        Config(app="my-vm", machine_id=None, port=4096, password="x", dry_run=False),
        log=ActivityLog("my-vm", enabled=False),
    )
    with pytest.raises(CommandError):
        commands.cmd_status(_ns(), r)


# --- config: VM configuration, NO events ---------------------------------------


def test_config_shows_guest_and_mounts_no_events(capsys, monkeypatch):
    commands.cmd_config(_ns(), _runner(monkeypatch, [_machine()]))
    out = capsys.readouterr().out
    assert "shared" in out and "cpus" in out  # guest
    assert "1024 MB" in out
    assert "/data" in out and "vol_1234" in out and "5GB" in out  # mounts
    assert "always" in out  # restart policy
    assert "app" in out  # process group from config.env.FLY_PROCESS_GROUP
    assert "event" not in out.lower()  # NO events in config


def test_config_json_is_raw_machine(capsys, monkeypatch):
    commands.cmd_config(_ns(json=True), _runner(monkeypatch, [_machine()]))
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == "8edd222b1e7968"
    assert payload["config"]["guest"]["memory_mb"] == 1024


# --- events: range filtering / --lines / --json ---------------------------------


def _event_rows(out):
    return [ln for ln in out.splitlines() if "started" in ln or "stopped" in ln
            or "starting" in ln]


def test_events_shows_all_by_default(capsys, monkeypatch):
    commands.cmd_events(_ns(), _runner(monkeypatch, [_events_machine()]))
    out = capsys.readouterr().out
    assert len(_event_rows(out)) == 3
    assert "requested_stop" in out  # INFO column from request.exit_event
    assert "exit_code=0" in out


def test_events_range_first_two(capsys, monkeypatch):
    commands.cmd_events(
        _ns(lines=None, event_range=":2"), _runner(monkeypatch, [_events_machine()])
    )
    assert len(_event_rows(capsys.readouterr().out)) == 2


def test_events_range_from_second(capsys, monkeypatch):
    commands.cmd_events(
        _ns(lines=None, event_range="2:"), _runner(monkeypatch, [_events_machine()])
    )
    assert len(_event_rows(capsys.readouterr().out)) == 2


def test_events_range_inclusive_slice(capsys, monkeypatch):
    commands.cmd_events(
        _ns(lines=None, event_range="1:2"), _runner(monkeypatch, [_events_machine()])
    )
    assert len(_event_rows(capsys.readouterr().out)) == 2


def test_events_lines_is_most_recent_n(capsys, monkeypatch):
    commands.cmd_events(
        _ns(lines=2), _runner(monkeypatch, [_events_machine()])
    )
    out = capsys.readouterr().out
    assert len(_event_rows(out)) == 2  # same as --range :2


def test_events_json(capsys, monkeypatch):
    commands.cmd_events(
        _ns(json=True), _runner(monkeypatch, [_events_machine()])
    )
    events = json.loads(capsys.readouterr().out)
    assert len(events) == 3


def test_events_empty(capsys, monkeypatch):
    m = _events_machine()
    m["events"] = []
    commands.cmd_events(_ns(), _runner(monkeypatch, [m]))
    assert capsys.readouterr().out.strip() == "(no events)"


def test_events_bad_range_is_config_error(monkeypatch):
    from vibectl.config import ConfigError

    with pytest.raises(ConfigError):
        commands.cmd_events(
            _ns(lines=None, event_range="a:b"), _runner(monkeypatch, [_events_machine()])
        )


# --- start/stop idempotence ----------------------------------------------------


def test_start_already_running_returns_zero(capsys, monkeypatch):
    r = _runner(monkeypatch, [_machine()])
    rc = commands.cmd_start(_ns(), r)
    assert rc == 0
    out = capsys.readouterr().out
    assert "already running" in out
    assert "fly machine start" not in out  # no start/wait issued


def test_stop_already_stopped_returns_zero(capsys, monkeypatch):
    r = _runner(monkeypatch, [_machine(state="stopped")])
    assert commands.cmd_stop(_ns(), r) == 0
    assert "already stopped" in capsys.readouterr().out


def test_start_uses_one_machine_list_call(monkeypatch):
    calls = []

    original = fly_invoke

    def spy(cmd, **kw):
        calls.append(list(cmd))
        out = json.dumps([_machine(state="stopped")]) if "list" in cmd else ""
        return CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=0, stdout=out, stderr=""
        )

    monkeypatch.setattr("vibectl.fly.invoke", spy)
    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: None)
    r = _runner(monkeypatch, [_machine(state="stopped")])
    assert commands.cmd_start(_ns(), r) == 0
    list_calls = [c for c in calls if "list" in c]
    assert len(list_calls) == 1  # VM_EXISTS + VM_RUNNING share the memoized call


# --- no raw output by default; renderers for every stream ----------------------


def test_adapter_execute_writes_exact_exit_log_line(tmp_path, monkeypatch):
    log = ActivityLog("my-vm", logs_dir=tmp_path)
    monkeypatch.setattr(
        "vibectl.fly.invoke",
        lambda cmd, **k: CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=7, stdout="", stderr=""
        ),
    )
    res = FlyAdapter(log).start("my-vm", "m1")
    assert res.is_err
    text = (tmp_path / "vibectl-my-vm.log").read_text()
    assert "fly machine start m1 -a my-vm -> exit 7" in text


def _exec_envelope(reply: dict) -> str:
    """What ``fly machine exec --json`` prints for one ``vm-tools state`` reply."""
    return json.dumps({"exit_code": 0, "stdout": json.dumps(reply), "stderr": ""})


def test_streaming_commands_pass_renderers(monkeypatch, capsys):
    seen = []

    def spy(cmd, *, cwd=None, label=None, live=False, renderer=None,
            sensitive=False, log=None):
        seen.append(
            {
                "cmd": list(cmd),
                "renderer": renderer,
                "live": live,
                "sensitive": sensitive,
            }
        )
        if "list" in cmd:
            out = json.dumps([_machine()])
        elif "exec" in cmd and "--json" in cmd:
            # `fly machine exec --json` answers with the envelope whose stdout
            # is the one `vm-tools state` JSON line (the ExecStore transport
            # `password` reads the state DB through); anything else is an error.
            remote = cmd[-1]
            if "schema-version" in remote:
                out = _exec_envelope({"ok": True, "data": {"version": 2}})
            else:
                out = _exec_envelope({"ok": True, "data": {"value": "recovered-pw"}})
        else:
            out = ""
        return CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=0, stdout=out, stderr=""
        )

    monkeypatch.setattr("vibectl.fly.invoke", spy)

    r = _runner(monkeypatch, [_machine()])

    # logs -> ui.logs_renderer
    assert commands.cmd_logs(_ns(watcher=False), r) == 0
    assert seen[-1]["renderer"] is ui.logs_renderer and seen[-1]["live"] is True

    # logs --watcher -> ui.exec_renderer via machine_exec
    assert commands.cmd_logs(_ns(watcher=True, lines=50), r) == 0
    assert seen[-1]["renderer"] is ui.exec_renderer and seen[-1]["live"] is True

    # exec -> ui.exec_renderer
    assert commands.cmd_exec(_ns(cmd=["--", "uptime"]), r) == 0
    assert seen[-1]["renderer"] is ui.exec_renderer and seen[-1]["live"] is True

    # password -> the state DB through ExecStore: the schema-version check
    # first (plain capture, never migrates), then ONE sensitive capture of
    # the state row; the reply is never echoed/logged and never live
    assert commands.cmd_password(_ns(), r) == 0
    schema_read, password_read = seen[-2], seen[-1]
    assert "vm-tools state schema-version" in schema_read["cmd"][-1]
    assert schema_read["sensitive"] is False
    assert "vm-tools state get-state --key opencode_password" in password_read["cmd"][-1]
    assert password_read["sensitive"] is True and password_read["live"] is False
    assert "recovered-pw" in capsys.readouterr().out  # printed RAW (its purpose)

    # a live adapter run WITHOUT an explicit renderer defaults to
    # ui.stdout_renderer — never a raw passthrough
    r.adapters.fly.execute(["logs", "-a", "my-vm"], live=True)
    assert seen[-1]["renderer"] is ui.stdout_renderer


def test_deploy_passes_deploy_renderer(tmp_path, monkeypatch):
    seen = []

    def spy(cmd, *, cwd=None, label=None, live=False, renderer=None,
            sensitive=False, log=None):
        seen.append({"renderer": renderer, "live": live})
        return CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=0, stdout="", stderr=""
        )

    monkeypatch.setattr("vibectl.fly.invoke", spy)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/fly")

    @contextlib.contextmanager
    def fake_tmp():
        yield tmp_path

    monkeypatch.setattr("vibectl.provision._temp_deploy_dir", fake_tmp)
    r = _runner(monkeypatch, [_machine()])
    assert commands.cmd_deploy(_ns(), r) == 0
    assert seen[-1]["renderer"] is ui.deploy_renderer and seen[-1]["live"] is True


def test_invoke_renderer_receives_rstripped_lines(monkeypatch):
    rendered = []

    class _Proc:
        def __init__(self):
            self.stdout = iter(["line-1\n", "line-2\n"])
            self.stderr = iter([])

        def wait(self):
            return 0

    monkeypatch.setattr("vibectl.fly.subprocess.Popen", lambda *a, **k: _Proc())
    res = fly_invoke(
        ["fly", "logs", "-a", "x"],
        live=True,
        renderer=lambda line, stream: rendered.append((line, stream)),
        log=ActivityLog("x", enabled=False),
    )
    # the renderer gets clean lines (no doubled newlines) ...
    assert rendered == [("line-1", "stdout"), ("line-2", "stdout")]
    # ... while the buffered CommandResult keeps the real newlines
    assert res.stdout == "line-1\nline-2\n"


def test_no_raw_output_by_default_from_adapter(capsys, monkeypatch):
    monkeypatch.setattr(
        "vibectl.fly.invoke",
        lambda cmd, **k: CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=0,
            stdout="raw-out\n", stderr="raw-err\n",
        ),
    )
    r = _runner(monkeypatch, [_machine()])
    r.adapters.fly.execute(["machine", "list", "-a", "my-vm", "--json"])
    captured = capsys.readouterr()
    assert "raw-out" not in captured.out and "raw-err" not in captured.err


def test_verbose_adapter_echoes_and_points_at_log(capsys, monkeypatch):
    monkeypatch.setattr(
        "vibectl.fly.invoke",
        lambda cmd, **k: CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=0,
            stdout="raw-out\n", stderr="raw-err\n",
        ),
    )
    r = _runner(monkeypatch, [_machine()])
    ui.set_verbose(True)
    try:
        r.adapters.fly.execute(["machine", "list", "-a", "my-vm", "--json"])
        captured = capsys.readouterr()
        assert "raw-out" in captured.out and "raw-err" in captured.err
        assert "full output:" in captured.err
    finally:
        ui.set_verbose(False)


# --- per-command errors / guards -----------------------------------------------


def test_precondition_messages_are_per_command():
    from vibectl.command_errors import message_for
    from vibectl.preconditions import Precondition

    assert message_for("prompt", Precondition.VM_RUNNING) != message_for(
        "password", Precondition.VM_RUNNING
    )
    assert message_for("exec", Precondition.VM_RUNNING) != message_for(
        "connect", Precondition.VM_RUNNING
    )
    # ErrorKind keys resolve per command too
    assert message_for("events", ErrorKind.MACHINE_NOT_FOUND) != message_for(
        "status", ErrorKind.MACHINE_NOT_FOUND
    )


def test_stopped_vm_fails_fast_per_command(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.setattr("vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly")

    class R:
        returncode = 0
        stdout = json.dumps([_machine(state="stopped")])
        stderr = ""

    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: R())

    rc = cli.main(["exec", "--", "uptime"])
    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("✗ vibectl exec:")
    assert "then re-run `vibectl exec ...`" in err
    assert "\x1b" not in err

    rc = cli.main(["password"])
    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("✗ vibectl password:")
    assert "then re-run `vibectl password`" in err
    assert "then re-run `vibectl exec ...`" not in err  # DIFFERENT wording


def test_command_error_never_headlines_flyctl_text(capsys):
    f = Failure(
        kind=ErrorKind.UNKNOWN,
        title="something",
        summary="`fly machine start` failed with exit 1",
        causes=("underlying cause",),
        suggestions=("do this",),
        raw="",
        cmd="fly machine start",
        rc=1,
        log_path=None,
        app="my-vm",
    )
    ui.command_error("start", f)
    err = capsys.readouterr().err
    first = err.splitlines()[0]
    assert first.startswith("✗ vibectl start:")
    assert "failed with exit" not in first  # underlying text is not the headline


def test_command_error_shows_log_path_and_verbose_raw(capsys):
    f = Failure(
        kind=ErrorKind.UNKNOWN,
        title="t",
        summary="s",
        causes=("c",),
        suggestions=("h",),
        raw="SECRET-FREE raw line",
        cmd="fly x",
        rc=1,
        log_path="/tmp/commands/x.log",
        app="my-vm",
    )
    ui.command_error("status", f)
    err = capsys.readouterr().err
    assert "full output: /tmp/commands/x.log" in err
    assert "raw line" not in err  # raw excerpt only with -v

    ui.set_verbose(True)
    try:
        ui.command_error("status", f)
        assert "raw line" in capsys.readouterr().err
    finally:
        ui.set_verbose(False)


def test_dry_run_skips_all_preconditions(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)

    def boom(*a, **k):
        raise AssertionError("preconditions must not run fly in --dry-run")

    monkeypatch.setattr("vibectl.fly.subprocess.run", boom)
    assert cli.main(["--dry-run", "start"]) == 0
    assert cli.main(["--dry-run", "exec", "--", "uptime"]) == 0
    assert cli.main(["--dry-run", "password"]) == 0


def test_verbose_flag_wired_in_main(monkeypatch):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    try:
        assert cli.main(["-v", "--dry-run", "status"]) == 0
        assert ui.verbose() is True  # the global flag reached ui
    finally:
        ui.set_verbose(False)

# --- regression: the REAL parser must define every flag a command reads -----

_REAL_MACHINE = _machine()


def _stub_fly(monkeypatch, payload=None):
    payload = json.dumps(payload if payload is not None else [_REAL_MACHINE])

    class R:
        returncode = 0
        stdout = payload
        stderr = ""

    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: R())


def test_config_through_real_parser_plain(monkeypatch, capsys):
    # regression: `vibectl config` crashed with AttributeError because the
    # config subparser had no --json while cmd_config read args.json.
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.setattr(
        "vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly"
    )
    _stub_fly(monkeypatch)
    assert cli.main(["config"]) == 0
    out = capsys.readouterr().out
    assert "cpu kind" in out and "shared" in out  # guest
    assert "/data" in out and "vol_1234" in out  # mounts
    assert "1024 MB" in out
    assert "always" in out  # restart policy
    assert "event" not in out.lower()  # NO event-log section


def test_config_through_real_parser_json(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.setattr(
        "vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly"
    )
    _stub_fly(monkeypatch)
    assert cli.main(["config", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)  # pure JSON stdout
    assert payload["id"] == _REAL_MACHINE["id"]
    assert payload["config"]["guest"]["memory_mb"] == 1024


def test_hand_built_namespace_without_json_is_tolerated(monkeypatch, capsys):
    # cmd_config/cmd_status/cmd_events must not crash on a Namespace that
    # lacks `.json`/`.event_range`/`.lines` (defensive getattr).
    _stub_fly(monkeypatch)
    r = _runner(monkeypatch, [_REAL_MACHINE])
    bare = argparse.Namespace()  # nothing on it
    assert commands.cmd_config(bare, r) == 0
    assert commands.cmd_status(bare, r) == 0
    assert commands.cmd_events(bare, r) == 0


# which attributes each command function reads (table-driven audit):
# every value MUST be defined by the corresponding subparser.
_ARG_SPECS = {
    "status": ("json",),
    "config": ("json",),
    "events": ("event_range", "lines", "json"),
    "logs": ("watcher", "lines"),
}


@pytest.mark.parametrize(
    "cmd,args", sorted(_ARG_SPECS.items())
)
def test_subparsers_define_the_attributes_commands_read(cmd, args, monkeypatch):
    _stub_fly(monkeypatch)
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.setattr(
        "vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly"
    )
    parsed = cli._parser().parse_args([cmd])
    for attr in args:
        assert hasattr(parsed, attr), (
            f"`{cmd}` command reads args.{attr} but its subparser "
            "does not define it"
        )
