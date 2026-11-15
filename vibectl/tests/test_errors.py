"""Diagnoses: friendly summaries + concrete suggestions, always redacted."""

import pytest

from vibectl import ui
from vibectl.config import ConfigError
from vibectl.errors import CommandError, Diagnosis, diagnose_api, diagnose_command
from vibectl.log import ActivityLog


def _log():
    log = ActivityLog("my-vm", enabled=False)
    log.add_secret("hunter2-secret")
    return log


def _diagnose(stderr="", stdout="", rc=1, cmd=("machine", "start", "m1", "-a", "my-vm")):
    return diagnose_command(
        cmd=list(cmd),
        rc=rc,
        stdout=stdout,
        stderr=stderr,
        app="my-vm",
        redact=_log().redact,
    )


# --- diagnose_command: catalog patterns --------------------------------------


def test_auth_pattern():
    d = _diagnose(stderr="Error: you are not logged in, please run fly auth login")
    assert "Not authenticated" in d.title or "Not authenticated" in d.summary
    assert any("fly auth login" in s for s in d.suggestions)


def test_app_not_found_pattern():
    d = _diagnose(stderr="Error: Could not find App \"nope\"")
    assert "not found" in d.title.lower()
    assert any("my-vm.env" in s for s in d.suggestions)  # concrete via app


def test_machine_not_found_pattern():
    d = _diagnose(stderr="Error: machine m123 not found")
    assert "machine" in d.title.lower()
    assert any("FLY_MACHINE_ID" in s for s in d.suggestions)


def test_wireguard_port_pattern():
    d = _diagnose(stderr="dial tcp 10.0.0.1:4096: connect: connection refused")
    assert "network" in d.title.lower() or "port" in d.title.lower()
    assert any("fly doctor" in s for s in d.suggestions)


def test_permission_403_pattern():
    d = _diagnose(stderr="HTTP 403: forbidden")
    assert "allowed" in d.title.lower()
    assert any("auth login" in s for s in d.suggestions)


def test_rate_limit_pattern():
    d = _diagnose(stderr="HTTP 429: too many requests")
    assert "rate limit" in d.title.lower()
    assert any("re-run" in s.lower() for s in d.suggestions)


def test_fallback_when_no_pattern_matches():
    d = _diagnose(stderr="something completely different", cmd=("logs", "-a", "my-vm"))
    assert "exited with code 1" in d.title
    assert d.causes  # generic causes present
    assert any("--dry-run" in s for s in d.suggestions)


def test_rc_130_is_interrupted():
    d = _diagnose(rc=130)
    assert "interrupted" in d.title.lower()


def test_raw_output_retained_and_redacted():
    d = _diagnose(stderr="OPENCODE_PASSWORD=hunter2-secret blew up")
    assert "hunter2-secret" not in d.raw
    assert "OPENCODE_PASSWORD=<redacted>" in d.raw
    assert d.raw  # never empty when there was output


def test_multiple_patterns_combine():
    d = _diagnose(stderr="could not find machine m1 (404); rate limit exceeded")
    assert d.causes and d.suggestions


def test_catalog_is_iterable_module_level():
    from vibectl import errors

    assert isinstance(errors.CATALOG, tuple) and len(errors.CATALOG) >= 8


# --- diagnose_api ------------------------------------------------------------


def _diagnose_api(**kw):
    base = dict(
        method="GET",
        path="/api/session",
        url="http://127.0.0.1:4096/api/session",
        status=None,
        detail="",
        exc_reason=None,
        app="my-vm",
        redact=_log().redact,
    )
    base.update(kw)
    return diagnose_api(**base)


def test_api_401_mentions_password():
    d = _diagnose_api(status=401)
    assert "credentials" in d.title.lower() or "401" in d.summary
    assert any("vibectl password" in s for s in d.suggestions)


def test_api_404_mentions_sessions():
    d = _diagnose_api(status=404, path="/api/session/ses_x")
    assert "not found" in d.title.lower()
    assert any("vibectl sessions" in s for s in d.suggestions)


def test_api_connection_refused():
    d = _diagnose_api(exc_reason="connection refused")
    assert "unreachable" in d.title.lower()
    assert any("vibectl connect" in s for s in d.suggestions)


def test_api_5xx():
    d = _diagnose_api(status=503)
    assert "server error" in d.title.lower()


# --- CommandError ------------------------------------------------------------


def test_command_error_is_config_error_and_carries_rc_diagnosis():
    d = _diagnose(rc=3)
    exc = CommandError(d)
    assert isinstance(exc, ConfigError)  # provision.init's handler must catch it
    assert exc.rc == 3
    assert exc.diagnosis is d
    assert str(exc) == d.summary
    assert isinstance(d, Diagnosis)


# --- review fixes: redaction, exit-code clamping, literal markup bodies ------


def test_diagnosis_never_contains_secret_from_command_line():
    d = diagnose_command(
        cmd=[
            "fly",
            "secrets",
            "set",
            "-a",
            "my-vm",
            "OPENCODE_PASSWORD=topsecret",
            "OPENROUTER_API_KEY=sk-or-abcdefgh12345678",
        ],
        rc=1,
        stdout="",
        stderr="something failed",
        app="my-vm",
        redact=_log().redact,
    )
    for field in (d.title, d.summary, d.cmd, d.raw):
        assert "topsecret" not in field
        assert "sk-or-abcdefgh12345678" not in field
    assert "OPENCODE_PASSWORD=<redacted>" in d.cmd


def test_invoke_spinner_detail_is_redacted(monkeypatch):
    import contextlib

    import vibectl.fly as flymod
    from vibectl.fly import Runner

    monkeypatch.setattr("vibectl.config.shutil.which", lambda *_a, **_k: "/usr/bin/fly")

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr("vibectl.fly.subprocess.run", lambda *a, **k: Result())
    from vibectl.config import Config

    r = Runner(
        Config(app="my-vm", machine_id="m", port=4096, password="x", dry_run=False)
    )
    r.log.add_secret("topsecret")
    # spy on the spinner: _invoke must pass a REDACTED command line as detail
    seen = {}

    def spy(label, detail=None):
        seen["label"] = label
        seen["detail"] = detail
        return contextlib.nullcontext()

    monkeypatch.setattr(flymod.ui, "spinner", spy)
    r._invoke(["fly", "secrets", "set", "-a", "my-vm", "OPENCODE_PASSWORD=topsecret"])
    assert "topsecret" not in seen["detail"]
    assert "OPENCODE_PASSWORD=<redacted>" in seen["detail"]


def test_cli_exit_code_clamps_http_status(monkeypatch, capsys):
    from vibectl import cli
    from vibectl.errors import CommandError

    def raise_401(args, r):
        d = diagnose_api(
            method="GET",
            path="/api/session",
            url="http://127.0.0.1:4096/api/session",
            status=401,
            detail="bad password",
            exc_reason=None,
            app="my-vm",
            redact=_log().redact,
        )
        raise CommandError(d)

    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setattr(cli, "_dispatch", raise_401)
    assert cli.main(["--dry-run", "status"]) == 2  # NOT 401 (& 255 in the shell)
    assert "401" in capsys.readouterr().err


def test_cli_exit_code_keeps_small_flyctl_rc(monkeypatch, capsys):
    from vibectl import cli
    from vibectl.errors import CommandError

    def raise_rc1(args, r):
        raise CommandError(_diagnose(rc=1))

    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.setattr(cli, "_dispatch", raise_rc1)
    assert cli.main(["--dry-run", "status"]) == 1  # fly's real rc is kept


def test_render_error_does_not_parse_markup_in_body(monkeypatch, capsys):
    d = diagnose_command(
        cmd=["fly", "logs", "-a", "my-vm"],
        rc=1,
        stdout="",
        stderr="weird [red]not markup[/] and [bold] output",
        app="my-vm",
        redact=_log().redact,
    )
    # plain mode: literal text, no exception, brackets preserved
    assert not ui.interactive()
    ui.render_error(d)
    err = capsys.readouterr().err
    assert "[red]not markup[/]" in err
    assert "[bold]" in err

    # interactive mode (Rich Panel): body must be literal Text, not markup
    monkeypatch.setattr(ui, "interactive", lambda: True)
    ui.render_error(d)  # must not raise MarkupError
    err2 = capsys.readouterr().err
    assert "[red]not markup[/]" in err2
    assert "Command failed" in err2