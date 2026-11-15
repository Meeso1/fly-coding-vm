"""Preconditions + per-command error message lookup (phase 1)."""

import shutil
from types import SimpleNamespace

from vibectl.command_errors import DEFAULT, PER_COMMAND, message_for
from vibectl.config import Config
from vibectl.preconditions import Precondition, Unmet, check, failure_for, unmet
from vibectl.result import ErrorKind, Result


def _cfg(**kw):
    base = dict(
        app="my-vm", machine_id=None, port=4096, password=None, dry_run=False
    )
    base.update(kw)
    return Config(**base)


def _adapters(machine_state=Result.Ok("started"), machine_info=None):
    return SimpleNamespace(
        fly=SimpleNamespace(
            machine_state=lambda app, mid=None: machine_state,
            machine_info=machine_info
            or (lambda app, mid=None: Result.Ok(object())),
            execute=lambda argv, **kw: Result.Ok(object()),
        )
    )


# --- local, cheap checks -------------------------------------------------------


def test_fly_installed(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/fly")
    assert check(Precondition.FLY_INSTALLED, cfg=_cfg(), adapters=_adapters()).is_ok
    monkeypatch.setattr(shutil, "which", lambda name: None)
    res = check(Precondition.FLY_INSTALLED, cfg=_cfg(), adapters=_adapters())
    assert res.is_err and res.error.kind == ErrorKind.NOT_INSTALLED


def test_local_opencode_cli(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode"
                         if name == "opencode" else None)
    assert check(Precondition.LOCAL_OPENCODE_CLI, cfg=_cfg(),
                 adapters=_adapters()).is_ok
    monkeypatch.setattr(shutil, "which", lambda name: None)
    res = check(Precondition.LOCAL_OPENCODE_CLI, cfg=_cfg(), adapters=_adapters())
    assert res.is_err and res.error.kind == ErrorKind.NOT_INSTALLED


def test_password_present():
    assert check(Precondition.PASSWORD_PRESENT, cfg=_cfg(password="x"),
                 adapters=_adapters()).is_ok
    res = check(Precondition.PASSWORD_PRESENT, cfg=_cfg(password=None),
                adapters=_adapters())
    assert res.is_err
    assert res.error.kind == ErrorKind.BAD_INPUT
    assert "vibectl password" in res.error.suggestions[0]


def test_app_configured():
    assert check(Precondition.APP_CONFIGURED, cfg=_cfg(), adapters=_adapters()).is_ok


# --- VM checks (stubbed adapters) ---------------------------------------------


def test_vm_running_ok_and_unmet():
    assert check(Precondition.VM_RUNNING, cfg=_cfg(),
                 adapters=_adapters(machine_state=Result.Ok("started"))).is_ok
    res = check(Precondition.VM_RUNNING, cfg=_cfg(),
                adapters=_adapters(machine_state=Result.Ok("stopped")))
    assert res.is_err and res.error.kind == ErrorKind.MACHINE_STOPPED
    assert "vibectl start" in res.error.suggestions[0]


def test_vm_exists_passes_machine_info_failure_through():
    missing = Result.Fail(
        failure_for(Unmet(Precondition.VM_EXISTS, "no machines", "deploy"))
    )
    adapters = SimpleNamespace(
        fly=SimpleNamespace(
            machine_info=lambda app, mid=None: missing,
            machine_state=lambda app, mid=None: missing,
        )
    )
    res = check(Precondition.VM_EXISTS, cfg=_cfg(), adapters=adapters)
    assert res.is_err and res.error.kind == ErrorKind.MACHINE_NOT_FOUND


# --- Unmet / failure_for -------------------------------------------------------


def test_unmet_and_failure_for():
    res = unmet(Precondition.VM_RUNNING, "the VM is 'stopped'", "start it")
    assert res.is_err
    f = res.error
    assert f.kind == ErrorKind.MACHINE_STOPPED
    assert f.summary == "the VM is 'stopped'"
    assert f.suggestions == ("start it",)
    assert f.rc == 2


# --- message_for: per-command beats DEFAULT beats generic ----------------------


def test_message_for_per_command_override_beats_default():
    per_command = PER_COMMAND["prompt"][Precondition.VM_RUNNING]
    assert per_command != DEFAULT[Precondition.VM_RUNNING]
    assert message_for("prompt", Precondition.VM_RUNNING) == per_command
    assert "prompt" in message_for("prompt", Precondition.VM_RUNNING)


def test_message_for_unknown_command_falls_back_to_default():
    assert message_for("no-such-command", Precondition.VM_RUNNING) == (
        DEFAULT[Precondition.VM_RUNNING]
    )


def test_message_for_unknown_key_is_generic():
    assert message_for("prompt", "bogus-key") == (
        "the command failed (bogus-key)"
    )


def test_message_for_lookup_is_always_per_command():
    # even when a per-command entry exists for the command, OTHER keys fall
    # back to DEFAULT (lookup per key, per command)
    assert message_for("prompt", Precondition.LOCAL_OPENCODE_CLI) == (
        DEFAULT[Precondition.LOCAL_OPENCODE_CLI]
    )
    assert message_for("password", Precondition.VM_RUNNING) != (
        message_for("prompt", Precondition.VM_RUNNING)
    )