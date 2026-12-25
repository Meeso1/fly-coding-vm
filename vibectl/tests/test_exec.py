"""Runner transport to the VM: `fly machine exec --json`, `--timeout`, `fly ssh sftp put`."""

import json
import shlex

import pytest

from vibectl.config import Config
from vibectl.errors import CommandError
from vibectl.fly import Runner, envelope_field
from vibectl.log import ActivityLog


def _runner(monkeypatch, reply, *, dry_run=False, rc=0, stderr=""):
    """A real Runner whose fly subprocess returns ``reply`` (str or cmd -> str)."""
    monkeypatch.setattr("vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly")
    cfg = Config(app="my-vm", machine_id="m123", port=4096, password="x", dry_run=dry_run)
    r = Runner(cfg, log=ActivityLog("my-vm", enabled=False))
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(list(cmd))

        class R:
            returncode = rc

        R.stdout = reply(cmd) if callable(reply) else reply
        R.stderr = stderr  # class bodies do not see the enclosing scope
        return R()

    monkeypatch.setattr("vibectl.fly.subprocess.run", fake_run)
    return r, seen


def _env(stdout: str, rc=0, stderr="") -> str:
    return json.dumps({"exit_code": rc, "stdout": stdout, "stderr": stderr})


# --- machine_exec_json ---------------------------------------------------------


def test_machine_exec_json_builds_the_json_exec_and_returns_the_envelope(monkeypatch):
    reply = _env(json.dumps({"ok": True, "data": {"version": 2}}))
    r, seen = _runner(monkeypatch, reply)
    envelope = r.machine_exec_json(["vm-tools", "state", "schema-version"])
    assert seen == [
        ["fly", "machine", "exec", "m123", "-a", "my-vm", "--json", "--",
         "vm-tools state schema-version"]
    ]
    assert envelope["exit_code"] == 0
    assert json.loads(envelope["stdout"]) == {"ok": True, "data": {"version": 2}}


def test_machine_exec_json_timeout_goes_before_the_separator(monkeypatch):
    r, seen = _runner(monkeypatch, _env("{}"))
    r.machine_exec_json(["vm-tools", "start-work", "o/r"], timeout=60)
    assert seen[-1][-5:] == ["--json", "--timeout", "60", "--", "vm-tools start-work o/r"]
    r.machine_exec(["uptime"], capture=True, timeout=90)  # plain exec too
    assert seen[-1][-4:] == ["--timeout", "90", "--", "uptime"]


def test_remote_tokens_round_trip_through_flyctl_word_splitting(monkeypatch):
    # flyctl takes ONE string after `--` and word-splits it WITHOUT a shell;
    # shlex-joining per token makes it split back into the same argv.
    remote = ["vm-tools", "state", "add-failure", "--text", "it's a note", "--", "$x"]
    r, seen = _runner(monkeypatch, _env("{}"))
    r.machine_exec_json(remote)
    assert seen[-1][6:8] == ["--json", "--"] and len(seen[-1]) == 9
    assert shlex.split(seen[-1][8]) == remote


def test_envelope_key_casing_is_tolerated(monkeypatch):
    r, _ = _runner(monkeypatch, json.dumps({"exitCode": "0", "Stdout": "{}", "STDERR": ""}))
    envelope = r.machine_exec_json(["true"])
    assert envelope_field(envelope, "exit_code") == "0"
    assert envelope_field(envelope, "stdout") == "{}"
    assert envelope_field(envelope, "stderr") == ""
    assert envelope_field(envelope, "missing") is None


def test_nonzero_remote_exit_surfaces_the_brief_json_error(monkeypatch):
    # flyctl itself exits 0; only the envelope shows the REMOTE failure, and
    # the remote command's own {"ok": false, "error": ...} line is the summary.
    stdout = json.dumps({"ok": False, "error": "unknown work item: wi"})
    r, _ = _runner(monkeypatch, _env(stdout, rc=1))
    with pytest.raises(CommandError) as excinfo:
        r.machine_exec_json(["vm-tools", "state", "set-status", "--work-item", "wi", "--status", "succeeded"])
    assert excinfo.value.failure.summary == "unknown work item: wi"
    assert excinfo.value.failure.rc == 1
    assert excinfo.value.rc == 1
    assert "unknown work item: wi" in excinfo.value.failure.raw


def test_nonzero_remote_exit_without_a_json_report_names_the_code(monkeypatch):
    r, _ = _runner(monkeypatch, _env("Segmentation fault", rc=139, stderr="core dumped"))
    with pytest.raises(CommandError) as excinfo:
        r.machine_exec_json(["uptime"])
    assert excinfo.value.failure.summary == "the command run on the VM exited with code 139"
    assert "core dumped" in excinfo.value.failure.raw


def test_non_json_or_non_object_output_is_a_command_error(monkeypatch):
    r, _ = _runner(monkeypatch, "Error: machine not found\n")
    with pytest.raises(CommandError, match="printed something other than JSON"):
        r.machine_exec_json(["uptime"])
    r, _ = _runner(monkeypatch, "[]")
    with pytest.raises(CommandError, match="did not print a JSON object"):
        r.machine_exec_json(["uptime"])


def test_machine_exec_json_dry_run_prints_the_equivalent_and_runs_nothing(monkeypatch, capsys):
    r, seen = _runner(monkeypatch, "", dry_run=True)
    assert r.machine_exec_json(["vm-tools", "state", "list-runs"]) == {}
    assert seen == []  # no subprocess in --dry-run
    out = capsys.readouterr().out
    assert out == "[dry-run] fly machine exec m123 -a my-vm --json -- 'vm-tools state list-runs'\n"


def test_machine_exec_capture_returns_stripped_stdout_without_json(monkeypatch):
    r, seen = _runner(monkeypatch, "  fine \n")
    assert r.machine_exec(["uptime"], capture=True) == "fine"
    assert "--json" not in seen[-1]


# --- sftp_put ------------------------------------------------------------------


def test_sftp_put_uses_quiet_mode_0600_and_the_machine(monkeypatch):
    r, seen = _runner(monkeypatch, "")
    r.sftp_put("prompt.txt", "/tmp/worker_prompt_abc.txt")
    assert seen == [[
        "fly", "ssh", "sftp", "put", "prompt.txt", "/tmp/worker_prompt_abc.txt",
        "-a", "my-vm", "--machine", "m123", "-q", "--mode", "0600",
    ]]


def test_sftp_put_failure_raises_a_command_error(monkeypatch):
    r, _ = _runner(
        monkeypatch, "", rc=1, stderr="sftp: put failed: file already exists"
    )
    with pytest.raises(CommandError) as excinfo:
        r.sftp_put("prompt.txt", "/tmp/worker_prompt_abc.txt")
    assert "file already exists" in excinfo.value.failure.raw


def test_sftp_put_dry_run_prints_the_equivalent(monkeypatch, capsys):
    r, seen = _runner(monkeypatch, "", dry_run=True)
    r.sftp_put("prompt.txt", "/tmp/worker_prompt_abc.txt")
    assert seen == []
    assert "fly ssh sftp put prompt.txt /tmp/worker_prompt_abc.txt" in capsys.readouterr().out
