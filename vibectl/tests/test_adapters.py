"""Adapters: typed Result-returning fly/api/local operations (phase 1)."""

import json

from vibectl.adapters import Adapters, FlyAdapter, LocalCLIAdapter, OpenCodeAPIAdapter
from vibectl.errors import CommandError, diagnose_api
from vibectl.fly import CommandResult
from vibectl.log import ActivityLog
from vibectl.result import ErrorKind, ErrorKind as EK

# Realistic `fly machine list -a <app> --json` shape (verified field names).
MACHINE_JSON = json.dumps(
    [
        {
            "id": "8edd222b1e7968",
            "name": "fly-coding-vm",
            "state": "started",
            "region": "iad",
            "image_ref": {
                "registry": "registry-1.fly.io",
                "repository": "fly-coding-vm",
                "tag": "deployment-01HV0",
            },
            "instance_id": "01HV0",
            "private_ip": "fdaa:1:2:3:4:5:6:7",
            "created_at": "2026-11-01T10:00:00Z",
            "updated_at": "2026-11-14T09:30:00Z",
            "host_status": "ok",
            "cordoned": False,
            "config": {
                "env": {"PATH": "/usr/bin"},
                "init": {"exec": ["/bin/sh", "-c", "entrypoint.sh"]},
                "guest": {"cpu_kind": "shared", "cpus": 2, "memory_mb": 1024},
                "metadata": {"fly_platform_version": "2"},
                "mounts": [{"encrypted": True, "path": "/data", "volume": "vol_1234"}],
                "image": "registry-1.fly.io/fly-coding-vm:deployment",
                "restart": {"policy": "always"},
            },
            "events": [
                {
                    "type": "start",
                    "status": "started",
                    "request": {"id": "req_1", "kind": "start"},
                    "source": "user",
                    "timestamp": 1761825600000,
                }
            ],
        }
    ]
)


def _adapter(monkeypatch, stdout=MACHINE_JSON, rc=0, stderr="", calls=None):
    log = ActivityLog("my-vm", enabled=False)

    def fake_invoke(cmd, *, cwd=None, label=None, live=False, renderer=None,
                    sensitive=False, log=None):
        if calls is not None:
            calls.append(list(cmd))
        return CommandResult(
            cmd=list(cmd), shown=" ".join(cmd), rc=rc, stdout=stdout, stderr=stderr
        )

    monkeypatch.setattr("vibectl.fly.invoke", fake_invoke)
    return FlyAdapter(log)


def test_machine_info_parses_real_shape(monkeypatch):
    a = _adapter(monkeypatch)
    res = a.machine_info("my-vm")
    assert res.is_ok
    m = res.unwrap()
    assert m.app == "my-vm"
    assert m.id == "8edd222b1e7968"
    assert m.name == "fly-coding-vm"
    assert m.state == "started"
    assert m.host_status == "ok"
    assert m.cordoned is False
    assert m.region == "iad"
    assert "fly-coding-vm" in m.image and "deployment-01HV0" in m.image
    assert m.guest == {"cpu_kind": "shared", "cpus": 2, "memory_mb": 1024}
    assert m.mounts == [{"encrypted": True, "path": "/data", "volume": "vol_1234"}]
    assert m.private_ip == "fdaa:1:2:3:4:5:6:7"
    assert m.created_at == "2026-11-01T10:00:00Z"
    assert m.updated_at == "2026-11-14T09:30:00Z"
    assert m.events and m.events[0]["type"] == "start"
    assert m.raw["id"] == "8edd222b1e7968"


def test_machine_state_uses_cache(monkeypatch):
    calls = []
    a = _adapter(monkeypatch, calls=calls)
    assert a.machine_state("my-vm").value == "started"
    assert a.machine_state("my-vm").value == "started"
    assert len(calls) == 1  # memoized: one fly call for N checks
    a.clear_cache()
    assert a.machine_state("my-vm").value == "started"
    assert len(calls) == 2


def test_machine_info_empty_list_is_machine_not_found(monkeypatch):
    a = _adapter(monkeypatch, stdout="[]")
    res = a.machine_info("my-vm")
    assert res.is_err
    assert res.error.kind == ErrorKind.MACHINE_NOT_FOUND


def test_machine_info_bad_json_is_unknown(monkeypatch):
    a = _adapter(monkeypatch, stdout="<html>not json</html>")
    res = a.machine_info("my-vm")
    assert res.is_err
    assert res.error.kind == ErrorKind.UNKNOWN


def test_machine_info_app_not_found(monkeypatch):
    a = _adapter(
        monkeypatch, rc=1, stdout="", stderr='Error: Could not find App "nope"'
    )
    res = a.machine_info("nope")
    assert res.is_err
    assert res.error.kind == ErrorKind.APP_NOT_FOUND


def test_machine_info_missing_machine_id(monkeypatch):
    a = _adapter(monkeypatch)
    res = a.machine_info("my-vm", machine_id="other-machine")
    assert res.is_err
    assert res.error.kind == ErrorKind.MACHINE_NOT_FOUND


def test_execute_ok_returns_command_output(monkeypatch):
    a = _adapter(monkeypatch, stdout="out\n", stderr="err\n")
    res = a.start("my-vm", "8edd222b1e7968")
    assert res.is_ok
    out = res.value
    assert out.stdout == "out\n" and out.stderr == "err\n" and out.rc == 0
    assert "machine start 8edd222b1e7968 -a my-vm" in out.shown


def test_execute_failure_returns_fail_not_raise(monkeypatch):
    a = _adapter(monkeypatch, rc=1, stdout="", stderr="you are not logged in")
    res = a.start("my-vm", "m1")
    assert res.is_err
    assert res.error.kind == ErrorKind.NOT_AUTHENTICATED


def test_execute_sensitive_failure_keeps_output_out_of_failure(monkeypatch):
    a = _adapter(monkeypatch, rc=1, stdout="top-password\n")
    res = a.machine_exec(
        "my-vm", "m1", ["cat", "/data/state/opencode_password"],
        capture=True, sensitive=True,
    )
    assert res.is_err
    assert res.error.raw == ""  # never leaks the recovered secret
    assert res.error.kind == ErrorKind.UNKNOWN


def test_machine_exec_capture_returns_stdout(monkeypatch):
    a = _adapter(monkeypatch, stdout="vm-line\n")
    res = a.machine_exec("my-vm", "m1", ["uptime"], capture=True)
    assert res.is_ok and res.value == "vm-line\n"


def test_typed_operations_build_expected_argv(monkeypatch):
    calls = []
    a = _adapter(monkeypatch, calls=calls)
    a.stop("my-vm", "m1")
    a.wait("my-vm", "m1")
    a.apps_create("new-vm")
    a.volumes_create("new-vm", region="iad", size=5)
    a.secrets_set("my-vm", {"OPENCODE_PASSWORD": "x"})
    a.deploy("my-vm", cwd="/tmp/w")
    a.app_logs("my-vm")
    a.machine_exec("my-vm", "m1", ["sh", "-c", "echo hi | wc -l"], live=True)
    assert calls == [
        ["fly", "machine", "stop", "m1", "-a", "my-vm"],
        ["fly", "machine", "wait", "m1", "-a", "my-vm", "--state", "started"],
        ["fly", "apps", "create", "new-vm"],
        ["fly", "volumes", "create", "data", "--region", "iad", "--size", "5",
         "-a", "new-vm"],
        ["fly", "secrets", "set", "-a", "my-vm", "OPENCODE_PASSWORD=x"],
        ["fly", "deploy", "-a", "my-vm"],
        ["fly", "logs", "-a", "my-vm"],
        ["fly", "machine", "exec", "m1", "-a", "my-vm", "--",
         "sh -c 'echo hi | wc -l'"],
    ]


def test_opencode_api_adapter_converts_errors(monkeypatch):
    log = ActivityLog("my-vm", enabled=False)
    adapter = OpenCodeAPIAdapter(log)
    r = object()

    def ok(r, method, path, body=None):
        return {"data": []}

    def api_fail(r, method, path, body=None):
        raise CommandError(
            diagnose_api(
                method="GET", path=path, url="http://127.0.0.1:4096" + path,
                status=401, detail="", exc_reason=None, app="my-vm",
                redact=lambda s: s,
            )
        )

    monkeypatch.setattr("vibectl.api.request", ok)
    assert adapter.request(r, "GET", "/api/session").value == {"data": []}
    monkeypatch.setattr("vibectl.api.request", api_fail)
    res = adapter.request(r, "GET", "/api/session")
    assert res.is_err and res.error.kind == EK.API_UNAUTHORIZED


def test_local_cli_adapter_which(monkeypatch):
    import shutil as shutil_mod

    log = ActivityLog("my-vm", enabled=False)
    local = LocalCLIAdapter(log)
    monkeypatch.setattr(shutil_mod, "which", lambda name: f"/usr/bin/{name}")
    assert local.which("opencode").value == "/usr/bin/opencode"
    monkeypatch.setattr(shutil_mod, "which", lambda name: None)
    res = local.which("opencode")
    assert res.is_err and res.error.kind == ErrorKind.NOT_INSTALLED


def test_local_cli_adapter_run_attached_inherits_stdio_and_logs(monkeypatch, tmp_path):
    log = ActivityLog("my-vm", logs_dir=tmp_path)
    local = LocalCLIAdapter(log)

    class Proc:
        returncode = 7

    monkeypatch.setattr("vibectl.adapters.subprocess.run", lambda argv, env=None, check=False: Proc())
    res = local.run_attached(["opencode", "--server", "http://x"], env={"A": "b"})
    assert res.is_ok and res.value == 7
    files = list((tmp_path / "vibectl-my-vm" / "commands").iterdir())
    assert len(files) == 1
    text = files[0].read_text()
    assert "attached run: output not captured" in text
    assert "opencode --server http://x" in text


def test_adapters_bundle_build():
    log = ActivityLog("my-vm", enabled=False)
    bundle = Adapters.build(log)
    assert isinstance(bundle.fly, FlyAdapter)
    assert isinstance(bundle.api, OpenCodeAPIAdapter)
    assert isinstance(bundle.local, LocalCLIAdapter)
    assert bundle.fly.log is log