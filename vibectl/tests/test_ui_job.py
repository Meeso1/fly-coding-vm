"""The single shared status line (ui.job): one line per command, no trail."""

import pytest

from vibectl import ui
from vibectl.config import Config
from vibectl.fly import Runner


class FakeStatus:
    """Records start/update/stop calls (stands in for rich.status.Status)."""

    def __init__(self, fake_console, text, spinner="dots"):
        self.fake_console = fake_console
        self.text = text
        self.spinner_name = spinner
        self.started = 0
        self.updates: list[str] = []
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def update(self, status=None, **kw):
        self.updates.append(status)


class FakeConsole:
    """Records statuses created and permanent lines printed."""

    def __init__(self):
        self.statuses: list[FakeStatus] = []
        self.printed: list[str] = []

    def status(self, text, spinner="dots"):
        s = FakeStatus(self, text, spinner)
        self.statuses.append(s)
        return s

    def print(self, *args, **kw):
        self.printed.append(" ".join(str(a) for a in args))


@pytest.fixture(autouse=True)
def _job_reset():
    ui._reset()
    ui._job_active = False
    ui._plain_override = False
    ui.set_verbose(False)
    yield
    ui._reset()
    ui._job_active = False
    ui._plain_override = False
    ui.set_verbose(False)


@pytest.fixture
def fake_console(monkeypatch):
    c = FakeConsole()
    monkeypatch.setattr(ui, "status_console", c)
    return c


@pytest.fixture
def interactive(monkeypatch):
    monkeypatch.setattr(ui, "interactive", lambda: True)


def test_one_line_replaced_by_final_output(fake_console, interactive, capsys):
    with ui.job("x"):
        with ui.spinner("A"):
            pass
        ui.step("B")
        with ui.spinner("C"):
            pass
        ui.line("FINAL")
    assert len(fake_console.statuses) == 1  # ONE shared status line
    st = fake_console.statuses[0]
    assert st.started == 1
    assert st.updates[0] == "[bold cyan]A…[/]"
    assert st.updates[1] == "[dim]·[/] B"
    assert st.updates[2] == "[bold cyan]C…[/]"
    assert st.stopped == 1  # settled (by ui.line) exactly once
    assert fake_console.printed == []  # no `· step` / `✓ done` trail
    assert "FINAL" in capsys.readouterr().out


def test_two_spinners_share_one_status(fake_console, interactive):
    with ui.job("x"):
        with ui.spinner("first"):
            pass
        with ui.spinner("second", detail="redacted"):
            pass
    assert len(fake_console.statuses) == 1  # not two independent spinners
    st = fake_console.statuses[0]
    assert st.updates == [
        "[bold cyan]first…[/]",
        "[bold cyan]second…[/] [dim]redacted[/]",
    ]
    assert st.stopped == 1  # job exit settles


def test_settle_mid_job_then_fresh_line(fake_console, interactive):
    with ui.job("init"):
        with ui.spinner("provision"):
            pass
        ui.settle()  # ends the line (e.g. final init output)
        assert fake_console.statuses[-1].stopped == 1
        with ui.spinner("deploying"):  # a LATER step starts a fresh line
            pass
    assert len(fake_console.statuses) == 2  # fresh single line
    assert all(s.started == 1 for s in fake_console.statuses)


def test_plain_and_disabled_jobs_create_no_status(fake_console, monkeypatch, capsys):
    monkeypatch.setattr(ui, "interactive", lambda: False)
    with ui.job("x"):
        assert isinstance(ui.spinner("A"), ui._NullSpinner)
        ui.step("B")
        ui.success("C")
    assert fake_console.statuses == []
    # enabled=False with interactive=True: still nothing
    monkeypatch.setattr(ui, "interactive", lambda: True)
    with ui.job("x", enabled=False):
        with ui.spinner("A"):
            pass
        ui.step("B")
        ui.success("C")
    assert fake_console.statuses == []
    assert fake_console.printed == ["[green]✓[/] C"]  # success stays a final line
    # --verbose disables the job line too
    ui.set_verbose(True)
    with ui.job("x"):
        with ui.spinner("A"):
            pass
    assert fake_console.statuses == []
    assert capsys.readouterr().out == ""  # byte-clean


def test_runner_run_emits_no_per_invoke_done_line(fake_console, monkeypatch):
    monkeypatch.setattr(ui, "interactive", lambda: True)

    class OkAdapter:
        def execute(self, args, **kw):
            class Res:
                class val:  # noqa: N801
                    rc = 0
                is_err = False
                value = val
            return Res()

    class Adapters:
        fly = OkAdapter()

    r = Runner.__new__(Runner)
    r.adapters = Adapters()
    r.run(["machine", "start", "-a", "x"])
    # the ONLY update is the invoke spinner label — never "✓ … done"
    assert fake_console.printed == []


class _StubFailure:
    summary = "it broke"
    causes = ("bad thing",)
    suggestions = ("try again",)
    log_path = None
    raw = ""
    kind = "unknown"
    precondition = None


class _StubDiagnosis:
    title = "t"
    summary = "s"
    causes = ("c",)
    suggestions = ("x",)
    raw = ""


@pytest.mark.parametrize(
    "fn",
    [
        lambda: ui.line("t"),
        lambda: ui.status_line("p ", "ok", "green"),
        lambda: ui.table(["h"], [["c"]]),
        lambda: ui.command_error("cmd", _StubFailure()),
        lambda: ui.render_error(_StubDiagnosis()),
        lambda: ui.warn("w"),
        lambda: ui.command_output("out", ""),
    ],
    ids="line status_line table command_error render_error warn command_output".split(),
)
def test_output_functions_settle_first(fake_console, monkeypatch, fn):
    monkeypatch.setattr(ui, "interactive", lambda: True)
    monkeypatch.setattr(
        "vibectl.command_errors.message_for", lambda command, kind: "nope"
    )
    calls = []
    monkeypatch.setattr(ui, "settle", lambda: calls.append(1))
    with ui.job("x"):
        del calls[:]  # ignore job entry's settle
        fn()
        assert calls == [1]  # each final-output path settles the live line first
    ui._reset()