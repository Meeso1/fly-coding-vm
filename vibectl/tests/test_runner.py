"""Runner always captures; failures diagnose; sensitive stays silent; ui gating."""

import json

import pytest

from vibectl import api, ui
from vibectl.config import Config
from vibectl.errors import CommandError
from vibectl.fly import Runner
from vibectl.log import ActivityLog


def _runner(monkeypatch, result, dry_run=False):
    monkeypatch.setattr("vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly")
    cfg = Config(
        app="my-vm", machine_id="m123", port=4096, password="x", dry_run=dry_run
    )
    # enabled log (redirected to the per-test tmp dir by conftest) so the
    # command-log path exists for the verbose tests
    r = Runner(cfg, ActivityLog("my-vm", dry_run=dry_run))
    r.log.add_secret("hunter2-secret")
    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: result)
    return r


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# --- capture semantics -------------------------------------------------------


def test_run_always_capture(capsys, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        seen["cmd"] = cmd
        return Result(stdout="hello\n")

    monkeypatch.setattr("vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly")
    r = _runner(monkeypatch, None)
    monkeypatch.setattr("vibectl.fly.subprocess.run", fake_run)
    assert r.run(["machine", "start", "m123", "-a", "my-vm"]) == 0
    assert seen["capture_output"] is True
    assert seen["text"] is True


def test_run_no_raw_output_by_default(capsys, monkeypatch):
    # PHASE 2: captured output is persisted, NOT echoed, unless -v/--verbose.
    r = _runner(monkeypatch, Result(stdout="out-line\n", stderr="err-line\n"))
    assert r.run(["machine", "status", "m123", "-a", "my-vm"]) == 0
    captured = capsys.readouterr()
    assert "out-line" not in captured.out
    assert "err-line" not in captured.err


def test_run_verbose_echoes_raw_output_to_matching_streams(capsys, monkeypatch):
    r = _runner(monkeypatch, Result(stdout="out-line\n", stderr="err-line\n"))
    ui.set_verbose(True)
    try:
        assert r.run(["machine", "status", "m123", "-a", "my-vm"]) == 0
        captured = capsys.readouterr()
        assert "out-line" in captured.out
        assert "err-line" in captured.err
        # the persisted command-log path is surfaced so it can be found
        assert "full output:" in captured.err
    finally:
        ui.set_verbose(False)


def test_run_failure_raises_command_error_with_diagnosis(monkeypatch, capsys):
    r = _runner(monkeypatch, Result(returncode=1, stderr="you are not logged in"))
    with pytest.raises(CommandError) as excinfo:
        r.run(["machine", "start", "m123", "-a", "my-vm"])
    d = excinfo.value.diagnosis
    assert d.rc == 1
    assert "not logged in" in d.raw


def test_run_failure_never_leaks_secrets(monkeypatch):
    r = _runner(monkeypatch, Result(returncode=1, stderr="password hunter2-secret"))
    with pytest.raises(CommandError) as excinfo:
        r.run(["machine", "start", "m123", "-a", "my-vm"])
    text = repr(excinfo.value.diagnosis)
    assert "hunter2-secret" not in text


def test_capture_returns_stdout_str(capsys, monkeypatch):
    r = _runner(monkeypatch, Result(stdout='{"data": []}'))
    out = r.capture(["machine", "list", "-a", "my-vm", "--json"])
    assert isinstance(out, str) and out == '{"data": []}'


def test_capture_sensitive_failure_has_no_raw(monkeypatch):
    r = _runner(monkeypatch, Result(returncode=1, stdout="top-password"))
    with pytest.raises(CommandError) as excinfo:
        r.capture(["ssh", "console"], sensitive=True)
    assert excinfo.value.diagnosis.raw == ""  # never shown/logged


def test_dry_run_run_prints_and_returns_zero(capsys, monkeypatch):
    r = _runner(monkeypatch, None, dry_run=True)
    rc = r.run(["machine", "start", "m123", "-a", "my-vm"])
    assert rc == 0
    assert "[dry-run] fly machine start m123 -a my-vm" in capsys.readouterr().out


# --- API --json purity -------------------------------------------------------


def test_messages_as_json_stdout_is_pure(monkeypatch, capsys):
    monkeypatch.setattr(api, "proxy_up", lambda r: __import__("contextlib").nullcontext())
    monkeypatch.setattr(
        api,
        "request",
        lambda r, m, p, **k: {
            "data": [
                {"id": "msg_1", "type": "user", "text": "hi", "time": {"created": 1}}
            ]
        },
    )
    api.messages(Runner(Config(app="my-vm", machine_id="m", port=4096, password="x", dry_run=False)), "ses_1", as_json=True)
    payload = json.loads(capsys.readouterr().out)  # must parse -> pure JSON stdout
    assert payload["messages"][0]["id"] == "msg_1"


# --- ui gating (tests run under capsys => plain / non-TTY) --------------------


def test_interactive_false_when_not_a_tty(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("VIBECTL_PLAIN", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setattr("sys.stderr", open("/dev/null"))  # not a tty
    assert ui.interactive() is False


def test_spinner_is_noop_in_plain_mode(capsys):
    assert not ui.interactive()
    before = capsys.readouterr()
    with ui.spinner("Starting machine") as _:
        pass
    after = capsys.readouterr()
    assert after.out == "" and after.err == ""


def test_render_error_plain_no_ansi(capsys):
    assert not ui.interactive()
    d = None
    from vibectl.errors import diagnose_command

    d = diagnose_command(
        cmd=["fly", "machine", "start", "m1", "-a", "my-vm"],
        rc=1,
        stdout="",
        stderr="not logged in",
        app="my-vm",
        redact=lambda s: s,
    )
    ui.render_error(d)
    err = capsys.readouterr().err
    assert "\x1b" not in err  # no ANSI escapes
    assert "Likely cause" in err
    assert "Try this" in err
    assert "not logged in" in err


def test_set_plain_disables_interactive(monkeypatch):
    ui.set_plain(True)
    try:
        assert ui.interactive() is False
    finally:
        ui.set_plain(False)