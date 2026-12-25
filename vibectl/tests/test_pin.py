"""vibectl connect-pin: writes go through `vm-tools state set-pin` (ExecStore)."""

import json
import shlex
import threading

from shared import CURRENT_SCHEMA_VERSION

from vibectl import cli, ui
from vibectl.config import Config
from vibectl.fly import Runner
from vibectl.log import ActivityLog
from vibectl.pin import (
    BOOT_ID_KEY,
    PIN_CLEARED_EXPIRY,
    PIN_TTL_SECONDS,
    connect_pin,
    pin_expiry,
)

SCHEMA_VERSION = CURRENT_SCHEMA_VERSION  # the stub VM runs the pinned schema


def _envelope(reply: dict) -> dict:
    return {"exit_code": 0, "stdout": json.dumps(reply), "stderr": ""}


def _dry_run_exec_line(remote_cmd: list[str]) -> str:
    """What the REAL Runner prints in --dry-run for one ``machine exec --json``.

    ``CommandAdapter.execute`` prints the fly equivalent instead of running
    fly (``[dry-run] fly machine exec <mid> -a <app> --json -- <cmd>``); the
    stub below mirrors that so dry-run output is what a user would see.
    """
    joined = " ".join(shlex.quote(a) for a in remote_cmd)
    return "[dry-run] " + shlex.join(
        ["fly", "machine", "exec", "m123", "-a", "my-vm", "--json", "--", joined]
    )


class _PinRunner:
    """Runner stub recording machine_exec_json calls (no fly/subprocess)."""

    def __init__(self, dry_run: bool, boot_id: str = "b001"):
        self.cfg = Config(
            app="my-vm", machine_id="m123", port=4096, password="x", dry_run=dry_run
        )
        self.boot_id = boot_id
        self.calls: list[list[str]] = []
        self.log = ActivityLog("my-vm", enabled=False)

    def machine_id(self) -> str:
        return "m123"

    def machine_exec_json(self, remote_cmd, *, sensitive=False, timeout=None):
        self.calls.append(list(remote_cmd))
        if self.cfg.dry_run:
            print(_dry_run_exec_line(remote_cmd))
            return {}
        method = remote_cmd[2]
        if method == "schema-version":
            return _envelope({"ok": True, "data": {"version": SCHEMA_VERSION}})
        if method == "get-state":
            return _envelope({"ok": True, "data": {"value": self.boot_id}})
        if method == "set-pin":
            return _envelope({"ok": True, "data": {}})
        raise AssertionError(f"unexpected vm-tools state method: {method}")

    def machine_exec(self, remote_cmd, **kw):
        raise AssertionError("the pin writes must go through machine_exec_json")


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def test_pin_expiry_is_now_plus_ttl():
    assert pin_expiry(1_000_000.0) == 1_000_000 + PIN_TTL_SECONDS


def test_pin_clears_via_an_expired_set_pin(monkeypatch):
    # No refresh thread; the initial write + the clear are exercised.
    monkeypatch.setattr(
        "vibectl.pin._refresh_loop", lambda r, store, stop, s, boot_id: None
    )
    r = _PinRunner(dry_run=False)
    with connect_pin(r):
        # schema-version, boot_id get-state, then the pin write
        assert [c[2] for c in r.calls] == ["schema-version", "get-state", "set-pin"]
        read = r.calls[1]
        assert _flag(read, "--key") == BOOT_ID_KEY == "boot_id"
        write = r.calls[-1]
        assert write[0:2] == ["vm-tools", "state"]
        assert _flag(write, "--boot-id") == "b001"
        # The expiry is epoch seconds as a FLOAT on the wire (`vm-tools state
        # set-pin --expiry` is type=float; the DB stores a REAL).
        assert float(_flag(write, "--expiry")) > 0
    # the clear: set-pin --expiry <in the past> (there is no delete-pin method)
    assert [c[2] for c in r.calls] == [
        "schema-version", "get-state", "set-pin", "set-pin",
    ]
    clear = r.calls[-1]
    assert float(_flag(clear, "--expiry")) == PIN_CLEARED_EXPIRY == 0
    assert _flag(clear, "--boot-id") == "b001"


def test_connect_pin_is_console_silent(monkeypatch, capsys):
    # The refresher thread must never write to the console (the 1f6ffba
    # invariant): the whole pin cycle writes nothing to out/err.
    monkeypatch.setattr(
        "vibectl.pin._refresh_loop", lambda r, store, stop, s, boot_id: None
    )
    r = _PinRunner(dry_run=False)
    with connect_pin(r):
        pass
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_connect_pin_dry_run_prints_only(capsys):
    r = _PinRunner(dry_run=True)
    with connect_pin(r):
        pass
    out = capsys.readouterr().out
    assert "fly machine exec" in out
    assert "vm-tools state get-state --key boot_id" in out  # the boot_id read
    assert "vm-tools state set-pin" in out  # write + clear equivalents shown
    assert "--boot-id" in out and "<boot-id>" in out  # unknown to the stub in --dry-run
    assert "refresh the connect pin" in out
    # the clear equivalent is an already-expired pin (float seconds on the wire)
    assert "--expiry 0.0" in out
    # dry-run writes NOTHING and runs no schema check: the boot_id read +
    # the write + the clear are all shown, nothing reached the VM
    assert [c[2] for c in r.calls] == ["get-state", "set-pin", "set-pin"]
    assert all(c[0:2] == ["vm-tools", "state"] for c in r.calls)


def test_dry_run_connect_shows_pin_commands(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setenv("OPENCODE_PASSWORD", "dummy-secret")
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.delenv("OC_PORT", raising=False)
    rc = cli.main(["--dry-run", "connect", "--web"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "fly machine exec" in out
    assert "vm-tools state set-pin" in out  # write + clear equivalents shown
    assert "refresh the connect pin" in out
    assert out.count("vm-tools state set-pin") == 2  # exactly: the write + the clear


def test_connect_pin_without_boot_id_writes_no_pin(monkeypatch, capsys):
    # An image without the boot_id row: no pin is written, no refresher runs,
    # the connect session still proceeds (best-effort) and stays silent.
    monkeypatch.setattr(
        "vibectl.pin._refresh_loop", lambda r, store, stop, s, boot_id: None
    )
    r = _PinRunner(dry_run=False, boot_id="")
    with connect_pin(r):
        pass
    assert [c[2] for c in r.calls] == ["schema-version", "get-state"]
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# --- the 1f6ffba invariant through the REAL Runner/adapters -----------------


def _real_runner(monkeypatch, *, verbose_echo: bool = False):
    """A real Runner whose fly subprocess answers `vm-tools state` envelopes."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        remote = cmd[-1] if "--" in cmd else ""
        if "schema-version" in remote:
            stdout = json.dumps(_envelope({"ok": True, "data": {"version": SCHEMA_VERSION}}))
        else:
            stdout = json.dumps(_envelope({"ok": True, "data": {}}))

        class R:
            returncode = 0
            stderr = ""

        R.stdout = stdout
        return R()

    monkeypatch.setattr("vibectl.fly.subprocess.run", fake_run)
    cfg = Config(app="my-vm", machine_id="m123", port=4096, password="x", dry_run=False)
    r = Runner(cfg, log=ActivityLog("my-vm"))  # enabled: command logs persist
    return r, calls


def test_refresher_thread_is_console_silent_through_the_real_runner(monkeypatch, capsys):
    # The refresher runs `store.set_pin` from a DAEMON thread while opencode
    # owns the terminal. Through the real Runner + adapters (spinner, command
    # log, verbose echo) a background pin write must print NOTHING — even
    # with -v/--verbose, which echoes captured output on the foreground thread.
    from vibectl.state import ExecStore

    r, calls = _real_runner(monkeypatch)
    store = ExecStore(r)  # schema check on the main thread (not verbose yet)
    assert calls[-1][-1].endswith("vm-tools state schema-version")
    capsys.readouterr()  # drop anything the schema check produced
    ui.set_verbose(True)
    try:
        thread = threading.Thread(target=store.set_pin, args=(pin_expiry(), "b001"))
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert calls[-1][0:2] == ["fly", "machine"] and "set-pin" in calls[-1][-1]
        background = capsys.readouterr()
        assert background.out == "" and background.err == ""

        # Contrast: the SAME write on the foreground thread does echo with -v
        # (proves the gating, not a silent runner, keeps the thread quiet).
        store.set_pin(pin_expiry(), "b001")
        foreground = capsys.readouterr()
        assert "full output:" in foreground.err
    finally:
        ui.set_verbose(False)
