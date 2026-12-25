"""Tests for ``vm-tools start-work``: the eight phases against a stubbed OpenCode API.

The API is an ``httpx.MockTransport`` whose handler records every request and
scripts permission effects / health results; the state DB is a migrated
temporary ``SqliteStore``; the git/token phase is replaced by a fake checkout
dir. The health check never sleeps: ``health_wait=0`` plus a recording
``sleep`` (or a patched ``work.time`` for the CLI-level tests).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import types
import uuid
from pathlib import Path

import httpx
import pytest
from shared import SqliteStore, migrate

from vm_tools import cli, github_app, work

REPO = "o/r"
TASK = "Fix the login bug and add a test for it"
COMMIT_CMD = "git commit -m wip"
PUSH_CMD = "git push -u origin main"
NO_DELEGATE_PATH = "/api/experimental/session/ses_worker/instructions/entries/worker-no-delegate"
PROMPT_PATH = "/api/session/ses_worker/prompt"
PERMISSION_PATH = "/api/session/ses_worker/permission"
MESSAGE_PATH = "/api/session/ses_worker/message"


class FakeOpenCode:
    """A scripted OpenCode API; records requests as ``(method, path, body)``."""

    def __init__(
        self,
        *,
        effects: list[str] | None = None,
        messages: list[dict] | None = None,
        session: dict | None = None,
        statuses: dict[tuple[str, str], int] | None = None,
    ):
        self.requests: list[tuple[str, str, object]] = []
        self.effects = list(effects or ["allow"])  # consumed per permission call; last repeats
        self.messages = messages if messages is not None else [{"role": "assistant", "parts": []}]
        self.session = session if session is not None else {"id": "ses_worker"}
        self.statuses = statuses or {}

    def client(self, store: SqliteStore) -> httpx.Client:
        """A client on the fake transport with the same basic auth ``oc_client`` uses."""
        return httpx.Client(
            base_url=work.OPENCODE_URL,
            auth=("opencode", store.get_state("opencode_password") or ""),
            transport=httpx.MockTransport(self.handler),
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, body))
        status = self.statuses.get((request.method, path))
        if status is not None:
            return httpx.Response(status, json={"error": "boom"})
        route = (request.method, path)
        if route == ("POST", "/api/session"):
            return httpx.Response(200, json={"data": {"id": "ses_worker"}})
        if route == ("DELETE", "/api/session/ses_worker"):
            return httpx.Response(200, json={"data": {"id": "ses_worker"}})
        if route == ("POST", PERMISSION_PATH):
            effect = self.effects.pop(0) if len(self.effects) > 1 else self.effects[0]
            return httpx.Response(200, json={"data": {"effect": effect}})
        if route == ("PUT", NO_DELEGATE_PATH):
            return httpx.Response(200, json={"data": {"value": body["value"]}})
        if route == ("POST", PROMPT_PATH):
            return httpx.Response(200, json={"data": {"id": "msg_1"}})
        if route == ("GET", MESSAGE_PATH):
            return httpx.Response(200, json={"data": self.messages})
        if route == ("GET", "/api/session/ses_worker"):
            return httpx.Response(200, json=self.session)
        return httpx.Response(404, json={"error": f"unexpected {request.method} {path}"})

    def paths(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.requests]

    def bodies(self, method: str, path: str) -> list[object]:
        return [body for m, p, body in self.requests if (m, p) == (method, path)]


class _Sleep:
    """A ``time.sleep`` replacement that records every call instead of waiting."""

    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


# --- fixtures ---------------------------------------------------------------


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A migrated state DB in a private ``$VM_STATE_DIR`` (direct CLI flow)."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("VM_STATE_DIR", str(state_dir))
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    store = SqliteStore(state_dir / "state.db")
    migrate(store.db_path)
    return store


@pytest.fixture
def store(db):
    db.set_state("opencode_password", "pw")
    return db


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """Replace the git/token phase with an existing checkout dir (no real git)."""
    dest = tmp_path / "work" / "r"
    dest.mkdir(parents=True)
    monkeypatch.setattr(work, "prepare_repo", lambda repo, branch, *, store, work_dir=None: dest)
    monkeypatch.setattr(work, "default_branch", lambda dest: "main")
    return dest


@pytest.fixture
def api(store):
    return FakeOpenCode()


def run_work(api, store, sleep=None, branch=None, **overrides):
    """``start_work`` against a fake API, without any real waiting."""
    sleep = _Sleep() if sleep is None else sleep
    params = dict(task=TASK, store=store, client=api.client(store), health_wait=0, sleep=sleep)
    params.update(overrides)
    return work.start_work(REPO, branch, **params)


# --- phase 1: the work item is registered first -----------------------------


def test_registers_work_item_first_with_pending_status(api, store, checkout):
    result = run_work(api, store)
    assert result.ok is True
    work_item_id = result.work_item_id
    assert str(uuid.UUID(work_item_id)) == work_item_id  # a UUID generated on the VM
    item = store.get_work_item(work_item_id)
    assert item["status"] == "pending"
    assert item["prompt"] == TASK
    assert (item["repo"], item["branch"]) == (REPO, None)
    assert (item["source"], item["starter_session_id"]) == ("cli", None)


def test_empty_coding_models_is_a_usage_error_without_work_item(api, store, checkout):
    result = run_work(api, store, coding_model=" , ")
    assert result.ok is False
    assert "--coding-model" in result.error
    assert result.work_item_id is None
    assert api.requests == []
    assert store.list_work_items() == []


def test_unreadable_prompt_file_reports_no_work_item(api, store, checkout):
    result = run_work(api, store, task=None, prompt_file="/no/such/file.txt")
    assert result.ok is False
    assert "cannot read prompt file" in result.error
    assert result.work_item_id is None
    assert store.list_work_items() == []


def test_prompt_file_is_read_and_stored(api, store, checkout, tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Do the thing.\n", encoding="utf-8")
    result = run_work(api, store, task=None, prompt_file=str(prompt))
    assert result.ok is True
    assert store.get_work_item(result.work_item_id)["prompt"] == "Do the thing.\n"


def test_read_prompt_requires_exactly_one_source(tmp_path):
    with pytest.raises(work.WorkError, match="exactly one"):
        work.read_prompt(None, None)
    with pytest.raises(work.WorkError, match="exactly one"):
        work.read_prompt("/x", "y")
    assert work.read_prompt(None, "t") == "t"


# --- phases 2-5: gate, session creation, model pin, permissions ---------------


def test_pre_session_gate_failure_aborts_before_any_session(api, store, monkeypatch):
    def boom(repo, branch, *, store, work_dir=None):
        raise work.WorkError("git ls-remote origin HEAD failed (exit 128)")

    monkeypatch.setattr(work, "prepare_repo", boom)
    result = run_work(api, store)
    assert result.ok is False
    assert result.error == "git ls-remote origin HEAD failed (exit 128)"
    assert result.work_item_id is not None  # the ID exists even though no session was created
    assert api.requests == []  # nothing reached the API
    assert store.get_work_item(result.work_item_id)["status"] == "pending"
    assert store.links_for("ses_worker") == []


def test_missing_password_fails_before_any_session(db, checkout):
    db.set_state("opencode_password", "")
    result = work.start_work(REPO, task=TASK, store=db, health_wait=0, sleep=_Sleep())
    assert result.ok is False
    assert "opencode_password" in result.error
    assert result.work_item_id is not None
    assert db.links_for("ses_worker") == []  # no session, no links


def test_oc_client_uses_basic_auth_from_the_state_db(store):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"data": []})

    with work.oc_client(store, transport=httpx.MockTransport(handler)) as client:
        client.get("/api/session")
    expected = "Basic " + base64.b64encode(b"opencode:pw").decode()
    assert seen["auth"] == expected
    assert client.base_url == work.OPENCODE_URL


def test_session_created_rooted_at_the_checkout_with_pinned_model(api, store, checkout):
    result = run_work(api, store)
    assert result.ok is True
    assert result.worker_sid == "ses_worker"
    (body,) = api.bodies("POST", "/api/session")
    assert body == {
        "location": {"directory": str(checkout)},
        "title": "o/r (worker)",
        "model": {"id": "tencent/hy4", "providerID": "openrouter"},
    }


def test_pin_model_payload_strips_exactly_one_openrouter_prefix():
    assert work.pin_model_payload("openrouter/tencent/hy4") == {
        "model": {"id": "tencent/hy4", "providerID": "openrouter"}
    }
    assert work.pin_model_payload("tencent/hy4")["model"]["id"] == "tencent/hy4"  # bare passes as is
    assert work.pin_model_payload("openrouter/openrouter/x")["model"]["id"] == "openrouter/x"  # one strip only
    assert work.pin_model_payload("  openrouter/mistralai/devstral-2512 ")["model"]["id"] == (
        "mistralai/devstral-2512"
    )


def test_custom_model_is_pinned_and_reported(api, store, checkout):
    result = run_work(api, store, model="openrouter/openai/gpt-5")
    assert result.ok is True
    assert result.model == "openrouter/openai/gpt-5"
    assert api.bodies("POST", "/api/session")[0]["model"] == {"id": "openai/gpt-5", "providerID": "openrouter"}


def test_permission_preflight_uses_json_bodies_for_commit_and_push(api, store, checkout):
    assert run_work(api, store).ok is True
    assert api.bodies("POST", PERMISSION_PATH) == [
        {"action": "shell", "resources": [COMMIT_CMD]},
        {"action": "shell", "resources": [PUSH_CMD]},
    ]


def test_permission_check_uses_the_requested_branch(api, store, checkout):
    assert run_work(api, store, branch="feat/x").ok is True
    assert api.bodies("POST", PERMISSION_PATH)[1] == {
        "action": "shell",
        "resources": ["git push -u origin feat/x"],
    }


def test_permission_deny_deletes_session_and_reports(store, checkout):
    api = FakeOpenCode(effects=["deny"])
    result = run_work(api, store)
    assert result.ok is False
    assert "does not allow" in result.error
    assert "`git commit -m wip` (effect deny)" in result.error
    assert "`git push -u origin main` (effect deny)" in result.error
    assert result.work_item_id is not None
    assert ("DELETE", "/api/session/ses_worker") in api.paths()
    assert ("POST", PROMPT_PATH) not in api.paths()  # nothing forwarded
    assert ("PUT", NO_DELEGATE_PATH) not in api.paths()
    assert store.links_for("ses_worker") == []


def test_permission_ask_is_treated_as_not_allowed(store, checkout):
    api = FakeOpenCode(effects=["ask"])
    result = run_work(api, store)
    assert result.ok is False
    assert "(effect ask)" in result.error
    assert ("DELETE", "/api/session/ses_worker") in api.paths()


def test_permission_race_is_absorbed_by_retries(store, checkout):
    sleep = _Sleep()
    api = FakeOpenCode(effects=["ask", "allow"])  # config not loaded yet on the first check
    result = run_work(api, store, sleep=sleep)
    assert result.ok is True
    assert len(api.bodies("POST", PERMISSION_PATH)) == 4  # two attempts x (commit, push)
    assert sleep.calls == [work.PERMISSION_RETRY_SECONDS, 0]  # one retry wait, one health check
    assert ("DELETE", "/api/session/ses_worker") not in api.paths()


def test_permission_gives_up_after_max_attempts(store, checkout):
    sleep = _Sleep()
    api = FakeOpenCode(effects=["ask"])
    result = run_work(api, store, sleep=sleep)
    assert result.ok is False
    assert len(api.bodies("POST", PERMISSION_PATH)) == 2 * work.PERMISSION_ATTEMPTS
    assert sleep.calls == [work.PERMISSION_RETRY_SECONDS] * (work.PERMISSION_ATTEMPTS - 1)
    assert ("DELETE", "/api/session/ses_worker") in api.paths()


# --- phase 6: instruction + wrapped prompt ----------------------------------


def test_no_delegate_instruction_is_put_before_the_prompt(api, store, checkout):
    assert run_work(api, store).ok is True
    (body,) = api.bodies("PUT", NO_DELEGATE_PATH)
    assert "WORKER" in body["value"] and str(checkout) in body["value"]
    assert "NEVER use the start-repo-work skill" in body["value"]
    order = api.paths()
    assert order.index(("PUT", NO_DELEGATE_PATH)) < order.index(("POST", PROMPT_PATH))


def test_wrapped_prompt_contains_all_scaffolding(api, store, checkout):
    result = run_work(api, store, branch="main")
    assert result.ok is True
    (body,) = api.bodies("POST", PROMPT_PATH)
    assert set(body) == {"text"}
    prompt = body["text"]
    wid = result.work_item_id

    # role, no-delegation, push-before-finish
    assert prompt.startswith("WORKER (do-stuff) session rooted at " + str(checkout))
    assert "NEVER use the start-repo-work skill" in prompt
    assert "refuse to delegate" in prompt
    assert "commit and push before finishing" in prompt
    assert "repo o/r, branch main" in prompt

    # token rule, summary path with {{SID}} substituted, work item ID
    assert 'export GITHUB_TOKEN="$(vm-tools token o/r)"' in prompt
    assert "401" in prompt and "refresh" in prompt
    assert f"/data/summaries/ses_worker.md" in prompt
    assert "vm-tools state put-summary --sid ses_worker --file /data/summaries/ses_worker.md" in prompt
    assert "{{SID}}" not in prompt and "{{" not in prompt  # every token filled
    assert f"work item {wid}" in prompt

    # models: coordinator for orchestration only, ordered coding fallbacks
    assert "openrouter/tencent/hy4" in prompt and "orchestration and planning only" in prompt
    first, second = "openrouter/~z-ai/glm-flash-latest", "openrouter/mistralai/devstral-2512"
    assert (
        f"For coding subagents use `{first}`; on unavailability / 429 / repeated errors fall through to `{second}`"
        in prompt
    )
    assert prompt.index(first) < prompt.index(second)
    assert "never rely on the server default model" in prompt

    # the two exact state commands and the completion rule
    assert f"vm-tools state set-status --work-item {wid} --status succeeded" in prompt
    assert f'vm-tools state add-failure --work-item {wid} --text "..."' in prompt
    assert (
        "set `succeeded` ONLY when the task is actually complete; a healthy session is not success" in prompt
    )
    assert "do NOT set the marker" in prompt
    assert "no network access" in prompt

    # the task text is the only caller-supplied content
    assert prompt.endswith("TASK:\n" + TASK)


def test_custom_coding_models_keep_order(api, store, checkout):
    result = run_work(api, store, coding_model=" b , a , c")
    assert result.coding_models == ("b", "a", "c")
    (body,) = api.bodies("POST", PROMPT_PATH)
    assert "use `b`; on unavailability / 429 / repeated errors fall through to `a`, then `c`, in that order" in body["text"]


def test_single_coding_model_has_no_fallback(api, store, checkout):
    assert run_work(api, store, coding_model="solo").ok is True
    (body,) = api.bodies("POST", PROMPT_PATH)
    assert "use `solo`; no fallback is configured" in body["text"]


def test_default_coding_models_are_split_stripped_and_ordered():
    assert work.parse_coding_models(work.DEFAULT_CODING_MODELS) == [
        "openrouter/~z-ai/glm-flash-latest",
        "openrouter/mistralai/devstral-2512",
    ]
    assert work.DEFAULT_MODEL == "openrouter/tencent/hy4"


def test_task_text_is_never_expanded(api, store, checkout):
    task = "literally {{SID}} and {{WORK_ITEM_ID}} and $HOME"
    assert run_work(api, store, task=task).ok is True
    (body,) = api.bodies("POST", PROMPT_PATH)
    assert body["text"].endswith("TASK:\n" + task)
    assert body["text"].count("/data/summaries/ses_worker.md") == 2  # the real SID, not the token


# --- phase 7: one health check, links, keep-the-session rule -----------------


def test_health_check_sleeps_once_then_inspects_without_polling(api, store, checkout):
    sleep = _Sleep()
    result = run_work(api, store, sleep=sleep, health_wait=15)
    assert result.ok is True
    assert result.state == "running"
    assert sleep.calls == [15]
    paths = api.paths()
    assert paths.count(("GET", MESSAGE_PATH)) == 1  # exactly one look
    assert ("GET", "/api/session/ses_worker") in paths
    assert ("DELETE", "/api/session/ses_worker") not in paths


def test_health_check_error_keeps_the_session_and_the_links(store, checkout):
    api = FakeOpenCode(messages=[{"role": "assistant", "error": "429 provider.free-limit"}])
    result = run_work(api, store)
    assert result.ok is False
    assert "worker session errored" in result.error and "provider.free-limit" in result.error
    assert result.work_item_id is not None
    assert ("DELETE", "/api/session/ses_worker") not in api.paths()  # a prompt was posted: keep it
    links = store.links_for("ses_worker")
    assert [(link["work_item_id"], link["role"]) for link in links] == [(result.work_item_id, "worker")]
    assert store.get_work_item(result.work_item_id)["status"] == "pending"  # marker only


def test_health_check_detects_a_failed_session_outcome(store, checkout):
    api = FakeOpenCode(session={"id": "ses_worker", "outcome": "failed"})
    result = run_work(api, store)
    assert result.ok is False
    assert "outcome failed" in result.error
    assert ("DELETE", "/api/session/ses_worker") not in api.paths()


def test_health_check_api_failure_is_reported_not_retried(store, checkout):
    api = FakeOpenCode(statuses={("GET", MESSAGE_PATH): 500})
    result = run_work(api, store)
    assert result.ok is False
    assert "health check failed" in result.error and "HTTP 500" in result.error
    assert ("DELETE", "/api/session/ses_worker") not in api.paths()
    # session, 2x permission, instruction, prompt, ONE failed look -> nothing retried
    assert len(api.requests) == 6
    assert api.paths().count(("GET", MESSAGE_PATH)) == 1


def test_assess_health_tolerates_wrapped_and_unwrapped_shapes():
    assert work.assess_health({"data": [{"error": None}]}, {"data": {"id": "s"}}) == work.HealthResult(True)
    assert work.assess_health([], {}) == work.HealthResult(True)
    structured = {"name": "ProviderError", "data": {"message": "rate limited"}}
    assert "rate limited" in work.assess_health([{"error": structured}], {}).error


def test_session_is_deleted_when_the_prompt_could_not_be_posted(store, checkout):
    api = FakeOpenCode(statuses={("POST", PROMPT_PATH): 500})
    result = run_work(api, store)
    assert result.ok is False
    assert "HTTP 500" in result.error
    assert ("DELETE", "/api/session/ses_worker") in api.paths()
    assert store.links_for("ses_worker") == []


def test_session_is_deleted_when_the_instruction_cannot_be_put(store, checkout):
    api = FakeOpenCode(statuses={("PUT", NO_DELEGATE_PATH): 404})
    result = run_work(api, store)
    assert result.ok is False
    assert ("POST", PROMPT_PATH) not in api.paths()
    assert ("DELETE", "/api/session/ses_worker") in api.paths()


def test_links_worker_and_starter_in_the_interactive_flow(api, store, checkout, monkeypatch):
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_global")
    result = run_work(api, store)
    assert result.ok is True
    item = store.get_work_item(result.work_item_id)
    assert (item["source"], item["starter_session_id"]) == ("session", "ses_global")
    worker_links = store.links_for("ses_worker")
    assert [(link["work_item_id"], link["role"]) for link in worker_links] == [(result.work_item_id, "worker")]
    starter_links = store.links_for("ses_global")
    assert [(link["work_item_id"], link["role"]) for link in starter_links] == [(result.work_item_id, "starter")]


def test_cli_flow_has_no_starter(api, store, checkout):
    assert "OPENCODE_SESSION_ID" not in os.environ
    result = run_work(api, store)
    assert result.ok is True
    item = store.get_work_item(result.work_item_id)
    assert (item["source"], item["starter_session_id"]) == ("cli", None)
    assert [link["role"] for link in store.links_for("ses_worker")] == ["worker"]


def test_explicit_starter_sid_wins_over_the_env(api, store, checkout, monkeypatch):
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_env")
    assert run_work(api, store, starter_sid="ses_explicit").ok is True
    item = store.list_work_items()[0]
    assert (item["source"], item["starter_session_id"]) == ("session", "ses_explicit")


def test_starter_from_env_reads_only_opencode_session_id():
    assert work.starter_from_env({}) is None
    assert work.starter_from_env({"OPENCODE_SESSION_ID": "  "}) is None
    assert work.starter_from_env({"OPENCODE_SESSION_ID": " ses_1 "}) == "ses_1"


# --- phase 8: the JSON / exit-code contract ----------------------------------


@pytest.fixture
def cli_api(store, monkeypatch):
    """Route the CLI's own ``oc_client`` to a fake API and make ``work.time`` never sleep."""
    api = FakeOpenCode()
    monkeypatch.setattr(work, "oc_client", lambda store, **kwargs: api.client(store))
    sleep = _Sleep()
    monkeypatch.setattr(work, "time", types.SimpleNamespace(sleep=sleep, time=work.time.time))
    api.sleep = sleep
    return api


def test_cli_ok_prints_one_json_line_and_exits_zero(capsys, store, checkout, cli_api):
    code = cli.main(["start-work", REPO, "main", "--task", TASK, "--model", "openrouter/tencent/hy4"])
    out = capsys.readouterr()
    assert code == 0
    assert out.err == ""
    lines = out.out.splitlines()
    assert len(lines) == 1
    reply = json.loads(lines[0])
    assert set(reply) == {"ok", "work_item_id", "worker_sid", "state", "model", "coding_models"}
    assert reply["ok"] is True
    assert reply["worker_sid"] == "ses_worker"
    assert reply["state"] == "running"
    assert reply["model"] == "openrouter/tencent/hy4"
    assert reply["coding_models"] == ["openrouter/~z-ai/glm-flash-latest", "openrouter/mistralai/devstral-2512"]
    assert store.get_work_item(reply["work_item_id"])["branch"] == "main"
    assert cli_api.sleep.calls == [15]  # the CLI default: one ~15 s health check


def test_cli_coding_model_argument_is_one_comma_separated_value(capsys, store, checkout, cli_api):
    code = cli.main(["start-work", REPO, "--task", TASK, "--coding-model", "x, y"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["coding_models"] == ["x", "y"]


def test_cli_error_prints_one_json_line_and_exits_non_zero(capsys, store, checkout, cli_api):
    cli_api.effects = ["deny"]
    code = cli.main(["start-work", REPO, "--task", TASK])
    out = capsys.readouterr()
    assert code == 1
    lines = out.out.splitlines()
    assert len(lines) == 1
    reply = json.loads(lines[0])
    assert set(reply) == {"ok", "error", "work_item_id"}
    assert reply["ok"] is False
    assert "does not allow" in reply["error"]
    assert reply["work_item_id"] in [item["id"] for item in store.list_work_items()]


def test_cli_gate_error_keeps_stdout_to_the_json_line(capsys, store, checkout, cli_api, monkeypatch):
    def boom(repo, branch, *, store, work_dir=None):
        raise RuntimeError("github api down")

    monkeypatch.setattr(work, "prepare_repo", boom)
    code = cli.main(["start-work", REPO, "--task", TASK])
    out = capsys.readouterr()
    assert code == 1
    reply = json.loads(out.out)
    assert reply["ok"] is False and "github api down" in reply["error"]
    assert out.out.count("\n") == 1


def test_cli_usage_requires_exactly_one_prompt_source(capsys, store):
    for argv in (
        ["start-work", REPO],
        ["start-work", REPO, "--task", "a", "--prompt-file", "b"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
        assert capsys.readouterr().out == ""  # usage errors never print JSON


def test_result_json_shapes():
    ok = work.WorkResult.running("w", "s", "m", ["a", "b"]).to_json()
    assert ok == {
        "ok": True,
        "work_item_id": "w",
        "worker_sid": "s",
        "state": "running",
        "model": "m",
        "coding_models": ["a", "b"],
    }
    assert work.WorkResult.failure("w", "boom").to_json() == {"ok": False, "error": "boom", "work_item_id": "w"}
    assert work.WorkResult.failure(None, "boom").to_json()["work_item_id"] is None


def test_brief_and_describe_are_one_line():
    assert work.brief(ValueError("a  b\nc\n")) == "a b c"
    assert work.brief(KeyError("GITHUB_APP_ID")) == "GITHUB_APP_ID"
    assert work.describe(work.WorkError("x\ny")) == "x y"
    assert work.describe(RuntimeError("nope")) == "RuntimeError: nope"


# --- no "continue work item" path -------------------------------------------


def test_there_is_no_continue_work_item_path(api, store, checkout, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["start-work", REPO, "--task", "x", "--work-item", "abc"])
    assert exc.value.code == 2  # a pre-existing ID cannot be passed
    capsys.readouterr()
    with pytest.raises(SystemExit):
        cli.main(["start-work", "--help"])
    help_text = capsys.readouterr().out.lower()
    for expected in ("--task", "--prompt-file", "--model", "--coding-model"):
        assert expected in help_text
    for forbidden in ("--work-item", "continue", "resume"):
        assert forbidden not in help_text
    assert [n for n in dir(work) if "continu" in n.lower() or "resume" in n.lower()] == []

    # every run is a new work item; a second call never reuses the first ID
    first = run_work(api, store)
    second = run_work(api, store)
    assert first.ok and second.ok
    assert first.work_item_id != second.work_item_id
    assert len(store.list_work_items()) == 2


# --- the repo gate (phase 2) with a fake git ----------------------------------


class _FakeGit:
    def __init__(self, fail_on: str | None = None):
        self.calls: list[tuple[str, ...]] = []
        self.fail_on = fail_on

    def __call__(self, *args, cwd=None, check=True):
        self.calls.append(args)
        if self.fail_on and self.fail_on in args:
            raise subprocess.CalledProcessError(128, ["git", *args])


def test_prepare_repo_exports_token_updates_checkout_and_verifies_auth(store, tmp_path, monkeypatch):
    fake = _FakeGit()
    monkeypatch.setattr(work, "_git", fake)
    monkeypatch.setattr(work, "get_or_mint_token", lambda repo, store=None: "ghs_fresh")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    work_dir = tmp_path / "work"

    dest = work.prepare_repo(REPO, "main", store=store, work_dir=work_dir)

    assert dest == work_dir / "r"
    assert os.environ["GITHUB_TOKEN"] == "ghs_fresh"  # exported for subsequent git operations
    assert fake.calls[0] == ("clone", "https://x-access-token:ghs_fresh@github.com/o/r.git", str(dest))
    tails = [call[-4:] for call in fake.calls]
    assert ("remote", "set-url", "origin", "https://github.com/o/r.git") in tails  # token stripped
    assert ("config", "credential.helper", work.CREDENTIAL_HELPER) in [call[-3:] for call in fake.calls]
    assert ("checkout", "main") in [call[-2:] for call in fake.calls]
    assert ("pull", "--ff-only") in [call[-2:] for call in fake.calls]
    assert fake.calls[-1][-3:] == ("ls-remote", "origin", "HEAD")


def test_prepare_repo_fetches_an_existing_checkout_and_skips_checkout(store, tmp_path, monkeypatch):
    fake = _FakeGit()
    monkeypatch.setattr(work, "_git", fake)
    monkeypatch.setattr(work, "get_or_mint_token", lambda repo, store=None: "ghs_fresh")
    work_dir = tmp_path / "work"
    (work_dir / "r" / ".git").mkdir(parents=True)

    dest = work.prepare_repo(REPO, None, store=store, work_dir=work_dir)

    assert dest == work_dir / "r"
    assert ("fetch", "origin", "--prune") in [call[-3:] for call in fake.calls]
    assert not any("clone" in call for call in fake.calls)
    assert not any("checkout" in call for call in fake.calls)


def test_prepare_repo_aborts_when_auth_verification_fails(store, tmp_path, monkeypatch):
    fake = _FakeGit(fail_on="ls-remote")
    monkeypatch.setattr(work, "_git", fake)
    monkeypatch.setattr(work, "get_or_mint_token", lambda repo, store=None: "ghs_fresh")
    with pytest.raises(work.WorkError, match="git ls-remote origin HEAD failed"):
        work.prepare_repo(REPO, None, store=store, work_dir=tmp_path / "work")


def test_default_branch_reads_origin_head(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="origin/trunk\n", stderr="")

    monkeypatch.setattr(work.subprocess, "run", fake_run)
    assert work.default_branch(Path("/root/work/r")) == "trunk"
    assert seen["cmd"][:4] == ["git", "-C", "/root/work/r", "symbolic-ref"]
    assert seen["kwargs"]["check"] is False

    monkeypatch.setattr(work.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, "", ""))
    assert work.default_branch(Path("/x")) == "main"  # unknown -> default


def test_resolve_branch_prefers_the_requested_branch(monkeypatch):
    monkeypatch.setattr(work, "default_branch", lambda dest: "trunk")
    assert work.resolve_branch(Path("/x"), "feat") == "feat"
    assert work.resolve_branch(Path("/x"), None) == "trunk"


# --- tokens: get_or_mint_token / vm-tools token -----------------------------


def test_get_or_mint_token_reuses_a_fresh_stored_token(store, monkeypatch):
    now = 1_000_000.0
    store.set_token(REPO, "ghs_stored", now + 600)
    monkeypatch.setattr(github_app, "mint_token_with_expiry", lambda repo, **kw: pytest.fail("minted"))
    assert github_app.get_or_mint_token(REPO, store=store, now=now) == "ghs_stored"


@pytest.mark.parametrize(
    "row",
    [None, {"token": "ghs_old", "expires_at": 1_000_030}, {"token": "", "expires_at": 9_999_999}],
)
def test_get_or_mint_token_mints_and_stores_when_none_is_usable(store, monkeypatch, row):
    now = 1_000_000.0
    if row is not None:
        store.set_token(REPO, row["token"], row["expires_at"])
    minted = []

    def fake_mint(repo, **kwargs):
        minted.append(repo)
        return "ghs_new", now + 3600

    monkeypatch.setattr(github_app, "mint_token_with_expiry", fake_mint)
    assert github_app.get_or_mint_token(REPO, store=store, now=now) == "ghs_new"
    assert minted == [REPO]
    assert store.get_token(REPO) == {"token": "ghs_new", "expires_at": now + 3600}


def test_mint_token_returns_the_token_string(monkeypatch):
    monkeypatch.setattr(github_app, "mint_token_with_expiry", lambda repo, **kw: ("ghs_x", 1.0))
    assert github_app.mint_token(REPO) == "ghs_x"


def test_token_cli_prints_a_usable_token(capsys, store, monkeypatch):
    monkeypatch.setattr(cli, "get_or_mint_token", lambda repo: "ghs_cli")
    assert cli.main(["token", REPO]) == 0
    out = capsys.readouterr()
    assert out.out == "ghs_cli\n"
    assert out.err == ""


def test_token_cli_reports_failures_on_stderr_only(capsys, store, monkeypatch):
    def boom(repo):
        raise RuntimeError("GITHUB_APP_ID is not set")

    monkeypatch.setattr(cli, "get_or_mint_token", boom)
    assert cli.main(["token", REPO]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "GITHUB_APP_ID is not set" in out.err


def test_save_token_stores_in_the_db_not_in_a_file(store, tmp_path):
    assert "stored" in work.save_token(REPO, "ghs_s", store=store)
    assert store.get_token(REPO)["token"] == "ghs_s"
    assert not (tmp_path / "state" / "gh_token").exists()


def test_expires_at_parses_github_iso_format():
    assert github_app._expires_at("2026-01-01T00:00:00Z", fallback=0.0) == 1767225600.0
    assert github_app._expires_at(None, fallback=42.0) == 42.0
    assert github_app._expires_at("garbage", fallback=42.0) == 42.0
