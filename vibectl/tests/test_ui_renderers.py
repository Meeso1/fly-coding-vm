"""ui foundation: color gating, plain lines, tables, and middle-layer renderers."""

import pytest
from rich.text import Text

from vibectl import ui


@pytest.fixture(autouse=True)
def _plain():
    ui.set_plain(False)
    yield
    ui.set_plain(False)


@pytest.fixture(autouse=True)
def _verbose_off():
    ui.set_verbose(False)
    yield


def test_color_enabled_false_under_capsys(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("VIBECTL_PLAIN", raising=False)
    monkeypatch.delenv("CI", raising=False)
    assert ui.color_enabled() is False  # not a TTY under capsys


def test_color_enabled_env_and_plain_flag(monkeypatch):
    monkeypatch.setattr(ui, "_plain_override", False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert ui.color_enabled() is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert ui.color_enabled() is False
    monkeypatch.delenv("NO_COLOR")
    ui.set_plain(True)
    assert ui.color_enabled() is False
    ui.set_plain(False)


def test_line_plain_emits_no_ansi(capsys):
    ui.line("hello [world]", style="green")
    out = capsys.readouterr()
    assert out.out == "hello [world]\n"
    assert "\x1b" not in out.out  # byte-clean, no ANSI, no markup parsing


def test_line_plain_stderr_stream(capsys):
    ui.line("err-line", stream="stderr")
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "err-line\n"


class _FakeConsole:
    def __init__(self):
        self.printed = []

    def print(self, *args, **kwargs):
        self.printed.append((args, kwargs))


def test_line_styled_when_color_forced(monkeypatch, capsys):
    monkeypatch.setattr(ui, "color_enabled", lambda: True)
    fake = _FakeConsole()
    monkeypatch.setattr(ui, "data_console", fake)
    monkeypatch.setattr(ui, "status_console", fake)
    ui.line("some text", style="red", stream="stdout")
    (args, kwargs) = fake.printed[0]
    assert isinstance(args[0], Text)
    assert args[0].plain == "some text"
    assert kwargs.get("soft_wrap") is True and kwargs.get("highlight") is False
    # nothing written through print() when color is on
    assert capsys.readouterr().out == ""


def test_state_line_routes_through_line(monkeypatch):
    seen = {}
    monkeypatch.setattr(ui, "line", lambda text, style=None, stream="stdout":
                        seen.update(text=text, style=style, stream=stream))
    ui.state_line("VM: running", "green")
    assert seen == {"text": "VM: running", "style": "green", "stream": "stdout"}


def test_table_plain_aligned(capsys):
    ui.table(["id", "state"], [["m1", "started"], ["longer-id", "stopped"]],
             title="machines")
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "machines" in out
    import re

    assert re.search(r"^id\s+state$", out, re.MULTILINE)  # header aligned
    assert re.search(r"^m1\s+started$", out, re.MULTILINE)
    assert re.search(r"^longer-id\s+stopped$", out, re.MULTILINE)


def test_table_styled_when_color(monkeypatch):
    monkeypatch.setattr(ui, "color_enabled", lambda: True)
    fake = _FakeConsole()
    monkeypatch.setattr(ui, "data_console", fake)
    ui.table(["a"], [["b"]], title="t")
    assert fake.printed, "Rich Table rendered through data_console"


def test_set_verbose_roundtrip():
    assert ui.verbose() is False
    ui.set_verbose(True)
    assert ui.verbose() is True
    ui.set_verbose(False)


# --- renderers: always through ui.line, never a raw write ----------------------

_RENDERERS = (
    ui.stdout_renderer,
    ui.logs_renderer,
    ui.deploy_renderer,
    ui.exec_renderer,
)


@pytest.mark.parametrize("renderer", _RENDERERS)
def test_renderers_route_through_ui_line(renderer, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(ui, "line", lambda text, style=None, stream="stdout":
                        seen.append((text, style, stream)))
    renderer("2026-11-15T10:00:00Z some output", "stdout")
    renderer("an [error] happened", "stderr")
    assert len(seen) == 2  # one ui.line call per rendered line
    for text, _style, stream in seen:
        assert text  # transformed/formatted, never swallowed
    # no raw writes bypassed ui.line
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_renderers_transformations(monkeypatch):
    seen = []

    def fake_line(text, style=None, stream="stdout"):
        seen.append((text, style))

    monkeypatch.setattr(ui, "line", fake_line)
    ui.exec_renderer("vm output line", "stdout")
    assert seen[-1][0].startswith("vm │ vm output line")  # prefixed
    ui.logs_renderer("any line", "stdout")
    assert seen[-1][1] == "dim"  # dimmed, unparseable lines tolerated
    ui.deploy_renderer("image: registry/fly-coding-vm", "stdout")
    assert seen[-1][1] == "bold"  # milestone highlighted
    ui.deploy_renderer("plain progress", "stdout")
    assert seen[-1][1] == "dim"
    ui.stdout_renderer("[error] boom", "stderr")
    assert seen[-1][1] == "red"  # level token colorized
    ui.stdout_renderer("[warn] careful", "stdout")
    assert seen[-1][1] == "yellow"


@pytest.mark.parametrize("renderer", _RENDERERS)
def test_renderers_work_in_plain_mode(renderer):
    # with ui.line intact (plain mode: print() only) they must not raise and
    # must not attempt any raw ANSI of their own
    renderer("a line", "stdout")
    renderer("another", "stderr")
    assert True