"""The direct-flow commands: `work`, `failures`, `sessions --grouped`, their guards."""

import argparse
import contextlib
import json
import re
import shlex

import pytest

from vibectl import api, cli, commands
from vibectl.config import Config, ConfigError
from vibectl.errors import CommandError
from vibectl.fly import CommandResult, Runner
from vibectl.log import ActivityLog

SCHEMA_VERSION = 2  # must match shared.CURRENT_SCHEMA_VERSION
_REMOTE_PROMPT_RE = re.compile(r"^/tmp/worker_prompt_[0-9a-f-]{36}\.txt$")


def _machine(state="started"):
    return {
        "id": "8edd222b1e7968",
        "name": "cold-dawn-7673",
        "state": state,
        "region": "iad",
        "host_status": "ok",
        "cordoned": False,
        "config": {"env": {}, "guest": {}, "mounts": [], "restart": {}},
        "events": [],
    }


def _envelope(reply) -> str:
    return json.dumps({"exit_code": 0, "stdout": json.dumps(reply), "stderr": ""})


class _Fly:
    """`fly.invoke` fake: machine list, `vm-tools state` envelopes, start-work."""

    def __init__(self, *, machine=None, state=None, links=None, start_work=None):
        self.machine = machine or _machine()
        self.state = state or {}
        self.links = links or {}
        self.start_work = start_work if start_work is not None else json.dumps(
            {"ok": True, "work_item_id": "wi-1", "worker_sid": "ses_w", "state": "running"}
        )
        self.calls: list[dict] = []

    def __call__(self, cmd, *, cwd=None, label=None, live=False, renderer=None,
                 sensitive=False, log=None):
        self.calls.append(
            {"cmd": list(cmd), "sensitive": sensitive, "live": live, "renderer": renderer}
        )
        out = ""
        if "list" in cmd:
            out = json.dumps([self.machine])
        elif "exec" in cmd and "--json" in cmd:
            remote = shlex.split(cmd[-1])
            if remote[0] == "sh":  # links_for_many: one reply line per sid
                out = json.dumps({
                    "exit_code": 0, "stderr": "",
                    "stdout": "".join(
                        json.dumps({"ok": True, "data": self.links.get(sid, [])}) + "\n"
                        for sid in remote[4:]
                    ),
                })
            else:
                method = remote[2]
                if method == "schema-version":
                    data = {"version": SCHEMA_VERSION}
                else:
                    data = self.state.get(method, [] if method.startswith("list") else {})
                out = _envelope({"ok": True, "data": data})
        elif "exec" in cmd:
            out = self.start_work
        return CommandResult(cmd=list(cmd), shown=" ".join(cmd), rc=0, stdout=out, stderr="")


def _runner(monkeypatch, fly, *, dry_run=False):
    monkeypatch.setattr("vibectl.fly.invoke", fly)
    cfg = Config(app="my-vm", machine_id=None, port=4096, password="x", dry_run=dry_run)
    return Runner(cfg, log=ActivityLog("my-vm", dry_run=dry_run))


def _ns(**kw):
    base = dict(prompt_file="p.txt", repo="o/r", model=commands.DEFAULT_MODEL,
                coding_model=commands.DEFAULT_CODING_MODELS, work_item=None, json=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _remote(cmd):
    return cmd[cmd.index("--") + 1]


# --- `vibectl work`: the direct flow ---------------------------------------------


def test_work_defaults_are_pinned_single_values():
    parsed = cli._parser().parse_args(["work", "p.txt", "--repo", "o/r"])
    assert commands.DEFAULT_MODEL == "openrouter/tencent/hy4"
    assert parsed.model == commands.DEFAULT_MODEL
    assert parsed.coding_model == commands.DEFAULT_CODING_MODELS
    # ONE comma-separated value (not a list), split on ',' and trimmed by the VM
    assert isinstance(parsed.coding_model, str)
    assert parsed.coding_model == (
        "openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512"
    )
    assert [m.strip() for m in parsed.coding_model.split(",")] == [
        "openrouter/~z-ai/glm-flash-latest", "openrouter/mistralai/devstral-2512"
    ]


def test_work_uploads_the_prompt_then_runs_start_work_on_the_vm(monkeypatch, tmp_path, capsys):
    prompt = tmp_path / "task.md"
    prompt.write_text("do the thing\nwith two lines\n")
    fly = _Fly()
    r = _runner(monkeypatch, fly)
    assert commands.cmd_work(_ns(prompt_file=str(prompt)), r) == 0
    kinds = [c["cmd"][1:3] for c in fly.calls]
    assert kinds == [["machine", "list"], ["ssh", "sftp"], ["machine", "exec"]]  # guard first
    upload = fly.calls[1]["cmd"]
    assert upload == ["fly", "ssh", "sftp", "put", str(prompt), upload[5],
                      "-a", "my-vm", "--machine", "8edd222b1e7968", "-q", "--mode", "0600"]
    remote = upload[5]
    assert _REMOTE_PROMPT_RE.match(remote)  # unique per invocation (sftp never overwrites)
    exec_cmd = fly.calls[2]["cmd"]
    assert exec_cmd[-4:] == ["--timeout", "60", "--", _remote(exec_cmd)]
    assert exec_cmd[-4] == "--timeout" and exec_cmd[-3] == "60"  # before `--`; exceeds the ~15 s health check
    assert _remote(exec_cmd) == (
        f"vm-tools start-work o/r --prompt-file {remote} "
        "--model openrouter/tencent/hy4 "
        "--coding-model 'openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512'"
    )  # `~` makes shlex quote the list; flyctl's word split restores the ONE value
    assert _remote(exec_cmd).count("--coding-model") == 1
    assert "openrouter/openrouter" not in _remote(exec_cmd)
    out = capsys.readouterr().out
    assert out == "work item: wi-1\nworker session: ses_w\nstate: running\n"
    # fire-and-forget: no connect session, no starter, no waiting/polling
    assert not any("connect" in c["cmd"] or "proxy" in c["cmd"] for c in fly.calls)
    assert len([c for c in fly.calls if "exec" in c["cmd"]]) == 1


def test_work_passes_custom_models_through(monkeypatch, tmp_path):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    fly = _Fly()
    commands.cmd_work(
        _ns(prompt_file=str(prompt), model="openrouter/a/b", coding_model="x/y, z/w"), _runner(monkeypatch, fly)
    )
    remote = _remote(fly.calls[-1]["cmd"])
    assert "--model openrouter/a/b --coding-model 'x/y, z/w'" in remote  # verbatim (shlex-quoted), VM splits/trims


def test_work_remote_prompt_names_are_unique_per_invocation(monkeypatch, tmp_path):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    fly = _Fly()
    r = _runner(monkeypatch, fly)
    commands.cmd_work(_ns(prompt_file=str(prompt)), r)
    commands.cmd_work(_ns(prompt_file=str(prompt)), r)
    uploads = [c["cmd"][5] for c in fly.calls if c["cmd"][1:3] == ["ssh", "sftp"]]
    assert len(set(uploads)) == 2 and all(_REMOTE_PROMPT_RE.match(u) for u in uploads)


def test_work_reports_a_failed_start_work_reply(monkeypatch, tmp_path):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    fly = _Fly(start_work=json.dumps({"ok": False, "error": "git clone failed", "work_item_id": "wi-9"}))
    with pytest.raises(CommandError) as excinfo:
        commands.cmd_work(_ns(prompt_file=str(prompt)), _runner(monkeypatch, fly))
    assert excinfo.value.failure.summary == "git clone failed (work item wi-9)"
    assert "vibectl sessions --grouped" in " ".join(excinfo.value.failure.suggestions)
    assert "wi-9" in " ".join(excinfo.value.failure.suggestions)


def test_work_rejects_an_unreadable_start_work_reply(monkeypatch, tmp_path):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    fly = _Fly(start_work="everything is fine, trust me\n")
    with pytest.raises(CommandError, match="printed no JSON line"):
        commands.cmd_work(_ns(prompt_file=str(prompt)), _runner(monkeypatch, fly))


def test_work_validates_repo_and_prompt_file_before_touching_the_vm(monkeypatch, tmp_path):
    fly = _Fly()
    r = _runner(monkeypatch, fly)
    with pytest.raises(ConfigError, match="owner/repo"):
        commands.cmd_work(_ns(prompt_file=str(tmp_path / "a"), repo="justarepo"), r)
    with pytest.raises(ConfigError, match="owner/repo"):
        commands.cmd_work(_ns(prompt_file=str(tmp_path / "a"), repo="a/b/c"), r)
    with pytest.raises(ConfigError, match="prompt file not found"):
        commands.cmd_work(_ns(prompt_file=str(tmp_path / "missing.md")), r)
    assert all("exec" not in c["cmd"] and "sftp" not in c["cmd"] for c in fly.calls)


def test_work_never_auto_starts_a_stopped_vm(monkeypatch, tmp_path, capsys):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    fly = _Fly(machine=_machine(state="stopped"))
    monkeypatch.setattr("vibectl.fly.invoke", fly)
    rc = cli.main(["work", str(prompt), "--repo", "o/r"])
    assert rc == 2
    err = capsys.readouterr().err
    assert err.startswith("✗ vibectl work:")
    assert "the VM is 'stopped', not 'started'" in err
    assert "`vibectl start`" in err and "NEVER auto-started" in err
    # only the machine-list lookup ran: no start, no upload, no exec
    assert [c["cmd"][1:3] for c in fly.calls] == [["machine", "list"]]


def test_work_dry_run_prints_the_upload_and_start_work_equivalents(monkeypatch, tmp_path, capsys):
    prompt = tmp_path / "task.md"
    prompt.write_text("x")
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.delenv("OC_PORT", raising=False)
    rc = cli.main(["--dry-run", "work", str(prompt), "--repo", "o/r"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[dry-run] fly ssh sftp put" in out
    assert "--machine '<machine-id>' -q --mode 0600" in out
    assert re.search(r"/tmp/worker_prompt_[0-9a-f-]{36}\.txt", out)
    assert "fly machine exec '<machine-id>' -a my-vm --timeout 60 --" in out
    assert "vm-tools start-work o/r --prompt-file" in out
    assert "--model openrouter/tencent/hy4" in out
    assert "openrouter/~z-ai/glm-flash-latest,openrouter/mistralai/devstral-2512" in out  # ONE value


# --- `vibectl failures` ----------------------------------------------------------


def _notes():
    return [
        {"id": "f1", "work_item_id": "wi-1", "description": "no network access\nfetch failed twice",
         "created_at": 1_700_000_000},
        {"id": "f2", "work_item_id": "wi-2", "description": "gave up", "created_at": 1_700_000_500},
    ]


def test_failures_dumps_the_agent_written_notes(monkeypatch, capsys):
    fly = _Fly(state={"list-failures": _notes()})
    assert commands.cmd_failures(_ns(), _runner(monkeypatch, fly)) == 0
    exec_cmd = fly.calls[-1]["cmd"]
    assert _remote(exec_cmd) == "vm-tools state list-failures"
    first_exec = next(c for c in fly.calls if "exec" in c["cmd"])
    assert _remote(first_exec["cmd"]) == "vm-tools state schema-version"  # schema checked first
    out = capsys.readouterr().out
    assert "2023-11-14" in out  # UTC epoch -> date
    lines = out.splitlines()
    assert any(l.endswith("wi-1  no network access") for l in lines)
    assert any(l.startswith(" " * 20 + "  fetch failed twice") for l in lines)  # continuation indented
    assert any(l.endswith("wi-2  gave up") for l in lines)


def test_failures_json_and_work_item_filter(monkeypatch, capsys):
    fly = _Fly(state={"list-failures": _notes()[:1]})
    r = _runner(monkeypatch, fly)
    assert commands.cmd_failures(_ns(json=True, work_item="wi-1"), r) == 0
    assert _remote(fly.calls[-1]["cmd"]) == "vm-tools state list-failures --work-item wi-1"
    assert json.loads(capsys.readouterr().out) == _notes()[:1]


def test_failures_when_there_are_none(monkeypatch, capsys):
    fly = _Fly()
    assert commands.cmd_failures(_ns(), _runner(monkeypatch, fly)) == 0
    assert capsys.readouterr().out.strip() == "(no failure notes)"


# --- `vibectl sessions --grouped` end to end --------------------------------------

_SESSIONS = {
    "ses_w": {"id": "ses_w", "title": "repo (worker)", "cost": 1.0, "parentID": None},
    "ses_c": {"id": "ses_c", "title": "repo (subagent)", "cost": 2.0, "parentID": "ses_w"},
    "ses_x": {"id": "ses_x", "title": "loose", "cost": 0.25},
    "ses_u": {"id": "ses_u", "title": "loose 2", "cost": 0.75},
}


def _api_pages():
    return {
        "/api/session?limit=200": {"data": [_SESSIONS["ses_w"], _SESSIONS["ses_c"], _SESSIONS["ses_x"]],
                                   "cursor": {"next": "CUR/NEXT"}},
        "/api/session?limit=200&cursor=CUR%2FNEXT": {"data": [_SESSIONS["ses_u"]], "cursor": {}},
        "/api/session/active": {"data": {"ses_c": {"type": "running"}}},
    }


def _stub_api(monkeypatch):
    # commands.py imports proxy_up by name; api.sessions() goes through api's
    monkeypatch.setattr(api, "proxy_up", lambda r: contextlib.nullcontext())
    monkeypatch.setattr(commands, "proxy_up", lambda r: contextlib.nullcontext())
    pages = _api_pages()
    seen = []
    def fake_request(r, method, path, **kw):
        seen.append(path)
        return pages[path]
    monkeypatch.setattr(api, "request", fake_request)
    return seen


def _grouped_fly():
    items = [{"id": "wi-1", "prompt": "p", "repo": "me/repo", "branch": None, "status": "pending",
              "source": "cli", "starter_session_id": None, "created_at": 1.0, "updated_at": 1.0}]
    links = {"ses_w": [{"work_item_id": "wi-1", "session_id": "ses_w", "role": "worker", "created_at": 1.0}]}
    return _Fly(state={"list-work-items": items}, links=links)


def test_grouped_sessions_reads_the_db_the_api_and_prints_the_report(monkeypatch, capsys):
    paths = _stub_api(monkeypatch)
    fly = _grouped_fly()
    assert commands.cmd_sessions(_ns(grouped=True), _runner(monkeypatch, fly)) == 0
    remotes = [_remote(c["cmd"]) for c in fly.calls if "exec" in c["cmd"]]
    assert remotes[0] == "vm-tools state schema-version"
    assert remotes[1] == "vm-tools state list-work-items"
    assert remotes[2].startswith("sh -c ") and 'vm-tools state links-for --sid "$s"' in remotes[2]
    assert remotes[2].endswith("sh ses_w ses_c ses_x ses_u")  # ONE exec for the whole listing
    assert paths[0] == "/api/session?limit=200"  # fully paginated: cursor.next followed
    assert paths[1] == "/api/session?limit=200&cursor=CUR%2FNEXT"
    assert paths[2] == "/api/session/active"
    out = capsys.readouterr().out
    assert "wi-1" in out and "running" in out and "$3.0000" in out and "me/repo" in out
    assert "ses_x" in out  # the ungrouped bucket row
    assert "total $4.0000 = grouped $3.0000 + ungrouped $1.0000 (4 sessions)" in out


def test_grouped_sessions_json_keeps_per_session_costs(monkeypatch, capsys):
    _stub_api(monkeypatch)
    fly = _grouped_fly()
    assert commands.cmd_sessions(_ns(grouped=True, json=True), _runner(monkeypatch, fly)) == 0
    report = json.loads(capsys.readouterr().out)
    (group,) = report["groups"]
    assert group["work_item_id"] == "wi-1" and group["status"] == "running"
    assert group["cost"] == 3.0
    assert [(s["id"], s["cost"], s["share"]) for s in group["sessions"]] == [
        ("ses_w", 1.0, 1.0), ("ses_c", 2.0, 1.0)
    ]
    assert report["ungrouped"]["cost"] == 1.0 and report["total_cost"] == 4.0


def test_grouped_sessions_dry_run_prints_equivalents_and_stops(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.delenv("OC_PORT", raising=False)
    monkeypatch.setattr(api, "proxy_up", lambda r: contextlib.nullcontext())
    monkeypatch.setattr(commands, "proxy_up", lambda r: contextlib.nullcontext())
    rc = cli.main(["--dry-run", "sessions", "--grouped"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vm-tools state list-work-items" in out
    assert "vm-tools state schema-version" not in out  # no schema check in dry-run
    assert "/api/session?limit=200" in out  # the curl equivalents


# --- every VM-requiring new command fails fast when the VM is off -----------------


@pytest.mark.parametrize(
    "argv,command",
    [
        (["failures"], "failures"),
        (["failures", "--work-item", "wi"], "failures"),
        (["sessions", "--grouped"], "sessions"),
        (["sessions", "--grouped", "--json"], "sessions"),
        (["metrics"], "metrics"),
        (["work", "p.txt", "--repo", "o/r"], "work"),
    ],
)
def test_new_commands_fail_fast_on_a_stopped_vm(monkeypatch, tmp_path, capsys, argv, command):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    (tmp_path / "p.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    fly = _Fly(machine=_machine(state="stopped"))
    monkeypatch.setattr("vibectl.fly.invoke", fly)
    rc = cli.main(argv)
    assert rc == 2
    err = capsys.readouterr().err
    assert err.startswith(f"✗ vibectl {command}:")
    assert "the VM is 'stopped', not 'started'" in err
    assert "`vibectl start`" in err
    assert [c["cmd"][1:3] for c in fly.calls] == [["machine", "list"]]  # nothing else ran
    assert not any("machine start" in c["cmd"] for c in fly.calls)  # never auto-started


def test_commands_needing_the_password_refuse_without_it(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    (tmp_path / "p.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    fly = _Fly()
    monkeypatch.setattr("vibectl.fly.invoke", fly)
    for argv in (["failures"], ["sessions", "--grouped"], ["work", "p.txt", "--repo", "o/r"]):
        assert cli.main(argv) == 2
        assert "OPENCODE_PASSWORD" in capsys.readouterr().err
    assert fly.calls == []  # refused before any fly call


def test_password_and_metrics_do_not_need_the_password_env(monkeypatch, capsys):
    # `password` recovers it and `metrics` never talks to the API: both only
    # need a running VM, so they are not in the password-required command set.
    assert "password" not in cli._PASSWORD_COMMANDS and "metrics" not in cli._PASSWORD_COMMANDS
    assert {"failures", "work", "sessions"} <= cli._PASSWORD_COMMANDS
