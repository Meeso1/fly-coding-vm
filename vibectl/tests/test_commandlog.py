"""CommandLog: FULL (untruncated, redacted, 0600) per-command output files."""

import os

from vibectl.commandlog import CommandLog, command_log_dir
from vibectl.log import ActivityLog


def test_command_log_dir_follows_vibectl_log_dir(log_root):
    from pathlib import Path as _Path

    d = command_log_dir("my-vm")
    assert d == log_root / "vibectl-my-vm" / "commands"
    assert command_log_dir("my-vm", logs_dir="/tmp/x") == (
        _Path("/tmp/x") / "vibectl-my-vm" / "commands"
    )


def _persist(tmp_path, **kw):
    log = ActivityLog("my-vm", logs_dir=tmp_path)
    log.add_secret("topsecret-value")
    cmdlog = CommandLog(log=log)
    base = dict(
        cmd=["fly", "machine", "start", "m1", "-a", "my-vm"],
        shown="fly machine start m1 -a my-vm",
        cwd="/tmp/work",
        rc=0,
        stdout="line-one\nline-two\n",
        stderr="",
        duration_s=1.23,
        sensitive=False,
    )
    base.update(kw)
    path = cmdlog.persist(**base)
    return log, path, (tmp_path / "vibectl-my-vm" / "commands" / os.path.basename(path))


def test_persist_writes_both_streams_full_no_truncation(tmp_path):
    long_out = "x" * 500 + "\n"  # far beyond the activity log's 400-char trim
    long_err = "y" * 600 + "\n"
    _, path, file = _persist(tmp_path, stdout=long_out, stderr=long_err)
    assert path is not None and file.exists()
    text = file.read_text()
    assert "x" * 500 in text  # FULL stdout, not trimmed
    assert "y" * 600 in text  # FULL stderr
    assert "# --- stdout ---" in text and "# --- stderr ---" in text
    assert "# when: " in text
    assert "# command: fly machine start m1 -a my-vm" in text
    assert "# cwd: /tmp/work" in text
    assert "# exit: 0" in text
    assert "# duration: 1.23s" in text
    assert text.startswith("# vibectl command log\n")


def test_persist_redacts_secrets_everywhere(tmp_path):
    log, path, file = _persist(
        tmp_path,
        stdout="the password is topsecret-value\n",
        stderr="also OPENCODE_PASSWORD=tokentokentoken\n",
        shown="fly secrets set -a my-vm OPENCODE_PASSWORD=topsecret-value",
    )
    text = file.read_text()
    assert "topsecret-value" not in text
    assert "tokentokentoken" not in text
    assert "<redacted>" in text
    # the # command: line uses the REDACTED shown (secrets appear in argv)
    assert "OPENCODE_PASSWORD=<redacted>" in text


def test_persist_sensitive_suppresses_both_streams(tmp_path):
    secret = "the-recovered-password"
    _, path, file = _persist(
        tmp_path, stdout=secret + "\n", stderr="noise\n", sensitive=True
    )
    assert path is not None and file.exists()
    text = file.read_text()
    assert secret not in text
    assert "noise" not in text
    assert "# (output suppressed: sensitive command)" in text


def test_persist_file_mode_0600(tmp_path):
    _, _, file = _persist(tmp_path)
    assert file.stat().st_mode & 0o777 == 0o600


def test_persist_pointer_line_in_activity_log_is_separate(tmp_path):
    log, path, file = _persist(tmp_path)
    assert path is not None
    log_text = log.path.read_text()
    # a SEPARATE pointer line, not a modification of the exit line
    assert "output: fly machine start m1 -a my-vm -> " in log_text
    assert os.path.basename(path) in log_text


def test_disabled_log_persists_nothing(tmp_path):
    log = ActivityLog("my-vm", enabled=False)
    cmdlog = CommandLog(log=log)
    assert cmdlog.persist(
        cmd=["fly", "logs"], shown="fly logs", cwd=None, rc=0,
        stdout="o\n", stderr="e\n", duration_s=0.1, sensitive=False,
    ) is None
    assert not (tmp_path / "vibectl-my-vm").exists()


def test_standalone_construction_and_disabled_without_logs_dir(tmp_path):
    cmdlog = CommandLog(app="my-vm", logs_dir=tmp_path, redact=lambda s: s)
    path = cmdlog.persist(
        cmd=["fly", "logs", "-a", "my-vm"], shown="fly logs -a my-vm", cwd=None,
        rc=0, stdout="hi\n", stderr="", duration_s=0.2, sensitive=False,
    )
    assert path is not None and os.path.exists(path)
    # without logs_dir the explicit form is disabled
    off = CommandLog(app="my-vm", redact=lambda s: s)
    assert off.persist(
        cmd=["fly", "logs"], shown="fly logs", cwd=None, rc=0,
        stdout="", stderr="", duration_s=0.0, sensitive=False,
    ) is None


def test_persist_never_raises_on_unwritable_dir(tmp_path):
    log = ActivityLog("my-vm", logs_dir=tmp_path)
    cmdlog = CommandLog(log=log)
    # a FILE where the commands dir would go -> mkdir fails -> None, no raise
    (tmp_path / "vibectl-my-vm").write_text("not a dir\n")
    assert cmdlog.persist(
        cmd=["fly", "logs"], shown="fly logs", cwd=None, rc=0,
        stdout="x\n", stderr="", duration_s=0.1, sensitive=False,
    ) is None


def test_file_name_is_timestamp_slug_suffix(tmp_path):
    import re

    _, path, _ = _persist(tmp_path)
    name = os.path.basename(path)
    assert re.fullmatch(
        r"\d{8}T\d{6}Z-fly-machine(-start)?(-m1)?-[0-9a-f]{6}\.log", name
    ), name