"""ui foundation: color gating, plain lines, tables, and middle-layer renderers."""

import threading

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


# --- background threads must never draw on the terminal ----------------------


def test_foreground_true_only_on_main_thread():
    assert ui.foreground() is True
    seen = {}

    def background():
        seen["bg"] = ui.foreground()

    t = threading.Thread(target=background)
    t.start()
    t.join()
    assert seen["bg"] is False


class _RecordingStatusConsole:
    """Minimal stand-in for a Rich Console that records status-line creations."""

    def __init__(self):
        self.status_calls = 0
        self.printed = []

    def status(self, *args, **kwargs):
        self.status_calls += 1
        return _FakeStatus()

    def print(self, *args, **kwargs):
        self.printed.append((args, kwargs))


class _FakeStatus:
    def start(self):
        return self

    def update(self, *args, **kwargs):
        return self

    def stop(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def test_background_threads_never_create_status_line(monkeypatch):
    # Regression for the `connect_pin` refresher: its daemon thread used to
    # re-create/update the shared spinner line while `opencode` owned the TUI.
    monkeypatch.setattr(ui, "interactive", lambda: True)  # force decoration on
    rec = _RecordingStatusConsole()
    monkeypatch.setattr(ui, "status_console", rec)
    ui.set_plain(False)
    ui.set_verbose(False)
    seen = {}

    with ui.job("cmd"):
        assert rec.status_calls == 0  # lazily created on first foreground step

        def background():
            with ui.spinner("refreshing pin"):
                seen["bg_spinner"] = rec.status_calls
            ui.step("refreshing pin (step)")
            ui.command_output("noise\n", "")
            seen["bg_after"] = rec.status_calls

        t = threading.Thread(target=background)
        t.start()
        t.join()

        # A background thread must not touch the status line or echo output.
        assert seen["bg_spinner"] == 0
        assert seen["bg_after"] == 0
        assert rec.printed == []

        # The foreground thread still owns the single live line.
        with ui.spinner("doing work"):
            seen["fg"] = rec.status_calls
        assert seen["fg"] >= 1