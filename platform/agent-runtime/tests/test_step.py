"""The one-boundary protocol (10.4, 11.8), driven as the runner drives it: a subprocess."""

import dataclasses
import hashlib
import json
import os
import stat
import subprocess
import sys

import pytest

from agent_runtime import step
from agent_runtime.tools import Tool, ToolCall
from tests.fakes import (
    DECIDE_MODULE,
    MANIFEST,
    MODEL_FREE_MANIFEST,
    FakeGateway,
    assert_redacted,
    chat_response,
    make_app,
    make_ca,
    make_decide_app,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def sandbox(agent_env, tmp_path):
    ca, cert, key = make_ca(tmp_path)
    gw = FakeGateway(cert, key)
    make_app(tmp_path / "app")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_")}
    env.update(agent_env, AGENT_GATEWAY_URL=gw.url, AGENT_GATEWAY_CA=str(ca))
    env.pop("PYTHONPATH", None)
    yield Sandbox(env, gw, tmp_path)
    gw.close()


class Sandbox:
    def __init__(self, env, gw, root) -> None:
        self.env, self.gw, self.root = env, gw, root
        self.state = root / "sandbox" / "state"
        self.workspace = root / "sandbox" / "workspace"
        self.outputs: list[str] = []

    def raw(self, data: bytes, close: bool = True, timeout: float = 30):
        p = subprocess.Popen(
            [sys.executable, "-m", "agent_runtime.step"],
            cwd=ROOT,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p.stdin.write(data)
        p.stdin.flush()
        if close:
            p.stdin.close()
        out, err = p.stdout.read(), p.stderr.read()  # stdin stays open when close is False
        rc = p.wait(timeout=timeout)
        if not close:
            p.stdin.close()
        text = out.decode()
        self.outputs += [text, err.decode()]
        assert_redacted(text, err.decode())
        assert len(out) <= 65536
        return rc, text, err.decode()

    def run(self, boundary, task=None, **kw):
        body = json.dumps({"boundary": boundary, "task": task or {"goal": "test"}}).encode()
        rc, text, err = self.raw(b"%d\n" % len(body) + body, **kw)
        out = json.loads(text) if text else None
        if out is not None:
            assert out["boundary"] == boundary
            assert out["done"] == (rc == 2)  # done exactly when the exit code is 2
            assert len(out["summary"]) <= 512
        return rc, out, err

    def seed(self, messages, usage=0, next_=0):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "state.json").write_text(
            json.dumps({"messages": messages, "usage": usage, "next": next_})
        )

    def saved(self) -> dict:
        return json.loads((self.state / "state.json").read_text())


def tool_call_state(name, args):
    return [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
    ]


def test_t18_session_model_tool_model_done(sandbox):
    gw = sandbox.gw
    gw.chat_replies = [
        (
            200,
            chat_response(
                tool_calls=[("write_report", {"text": "all good"}), ("get_pod", {"name": "p"})]
            ),
        ),
        (200, chat_response("finished")),
    ]
    rc, out, _ = sandbox.run(0)
    assert (rc, out["kind"], out["tool"], out["usage"]) == (
        0,
        "model",
        None,
        {"input_tokens": 10, "output_tokens": 5},
    )
    req = gw.chat_requests[0]
    assert req["auth"].startswith("Bearer eyJ")
    body = req["body"]
    assert body["model"] == "test-model" and body["parallel_tool_calls"] is False
    assert [t["function"]["name"] for t in body["tools"]] == [t["name"] for t in MANIFEST["tools"]]
    assert sandbox.saved()["messages"][-1]["tool_calls"][0]["function"]["name"] == "write_report"
    assert len(sandbox.saved()["messages"][-1]["tool_calls"]) == 1  # first tool call only

    rc, out, _ = sandbox.run(1)
    assert (rc, out["kind"], out["tool"]) == (0, "tool", "write_report")
    assert (sandbox.workspace / "report.md").read_text() == "all good"
    assert not (sandbox.workspace / "pod-p").exists()

    rc, out, _ = sandbox.run(2)
    assert (rc, out["done"], out["summary"]) == (2, True, "finished")
    assert gw.chat_requests[1]["body"]["messages"][-1]["role"] == "tool"

    # One token request across three boundary processes: the persisted token is reused.
    assert len(gw.token_requests) == 1
    assert gw.token_requests[0]["client_id"] == "agent-tenant-test-conformance"
    for n in range(3):
        assert (sandbox.state / f"{n}.started").exists() and (sandbox.state / f"{n}.done").exists()
    for f in ("state.json", "token.json"):
        assert stat.S_IMODE((sandbox.state / f).stat().st_mode) == 0o600
    assert sandbox.saved()["next"] == 3
    assert_redacted(*sandbox.outputs)


def test_stdin_is_never_read_to_eof(sandbox):
    sandbox.gw.chat_replies = [(200, chat_response("done"))]
    rc, out, _ = sandbox.run(0, close=False)
    assert rc == 2 and out["done"] is True


@pytest.mark.parametrize(
    "data",
    [
        b"",  # no header at all
        b"0\n",  # zero length
        b"abc\n{}",  # not a number
        b"+12\n" + b"x" * 12,  # int() would accept this; the protocol does not
        b"65537\n" + b"x" * 65537,  # over the 64 KiB input bound
        b"99999999999999999999\n",  # oversized header line
        b'20\n{"boundary": 0}',  # fewer bytes than announced, then EOF
        b"9\nnot json!",  # invalid JSON
        b"2\n[]",  # not an object
        b'13\n{"task": {}}',  # no boundary
        b'31\n{"boundary": true, "task": {}}',  # boolean is not a boundary number
    ],
)
def test_t25_malformed_input_exits_5_without_output(sandbox, data):
    rc, text, _ = sandbox.raw(data)
    assert (rc, text) == (5, "")
    assert not sandbox.state.exists() or not any(sandbox.state.glob("*.started"))


def test_t25_boundary_mismatch_exits_5_and_changes_nothing(sandbox):
    rc, out, _ = sandbox.run(3)
    assert rc == 5 and out["summary"] == "boundary mismatch" and out["done"] is False
    assert (
        not (sandbox.state / "3.started").exists() and not (sandbox.state / "state.json").exists()
    )


def test_t25_replayed_boundary_is_a_mismatch(sandbox):
    sandbox.gw.chat_replies = [(200, chat_response(tool_calls=[("boom", {})]))]
    assert sandbox.run(0)[0] == 0
    rc, _, _ = sandbox.run(0)
    assert rc == 5 and len(sandbox.gw.chat_requests) == 1


@pytest.mark.parametrize("kind", ["string", "list", "nested", "wide"])
def test_huge_tool_results_are_truncated_structurally(sandbox, kind):
    sandbox.seed(tool_call_state("huge", {"kind": kind}))
    rc, out, _ = sandbox.run(0)
    assert rc == 0 and out["kind"] == "tool"
    content = sandbox.saved()["messages"][-1]["content"]
    assert len(content.encode()) <= step.MAX_TOOL_RESULT
    json.loads(content)  # still valid JSON


def test_tool_exception_is_data_for_the_model(sandbox):
    sandbox.seed(tool_call_state("boom", {}))
    rc, _, _ = sandbox.run(0)
    assert rc == 0
    assert json.loads(sandbox.saved()["messages"][-1]["content"]) == {"error": "KeyError"}


@pytest.mark.parametrize("name,args", [("nope", {}), ("write_report", "not-a-dict")])
def test_unknown_tool_or_bad_arguments_exit_3(sandbox, name, args):
    messages = tool_call_state(name, {})
    messages[-1]["tool_calls"][0]["function"]["arguments"] = json.dumps(args)
    sandbox.seed(messages)
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and out["kind"] == "tool" and out["done"] is False


def test_tools_not_matching_the_manifest_exit_3(sandbox):
    (sandbox.root / "sandbox").mkdir(exist_ok=True)
    (sandbox.root / "sandbox" / "extra_tool").write_text("1")
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and "do not match" in out["summary"]
    assert sandbox.gw.chat_requests == [] and not (sandbox.state / "0.started").exists()


def test_manifest_declaring_remote_write_exits_3(sandbox):
    manifest = {
        **MANIFEST,
        "tools": [*MANIFEST["tools"], {"name": "delete_pod", "effect": "remote_write"}],
    }
    make_app(sandbox.root / "app", manifest)
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and "not admitted" in out["summary"]


@pytest.mark.parametrize(
    ("tool", "says"),
    [
        ({"name": "run_it", "effect": "sandbox_execute"}, "not admitted"),
        ({"name": "skill_run", "effect": "workspace_read"}, "keeps for skills"),
    ],
)
def test_manifest_tool_with_the_launchers_effect_or_name_exits_3(sandbox, tool, says):
    # skills.md 7.1 and 8.3: the effect and the three names belong to the runtime
    make_app(sandbox.root / "app", {**MANIFEST, "tools": [*MANIFEST["tools"], tool]})
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and says in out["summary"]


@pytest.mark.parametrize("status,rc", [(403, 3), (429, 4)])
def test_model_403_is_agent_error_and_429_is_budget(sandbox, status, rc):
    sandbox.gw.chat_replies = [(status, {"error": {"message": "denied"}})]
    got, out, _ = sandbox.run(0)
    assert got == rc and out["done"] is False and len(sandbox.gw.chat_requests) == 1


@pytest.mark.parametrize("status", [400, 404, 422])
def test_a_request_the_model_endpoint_rejects_is_an_agent_error_with_only_the_status(
    sandbox, status
):
    leak = "sk-leaky-request-content"
    sandbox.gw.chat_replies = [(status, {"error": {"message": leak}})]
    rc, out, err = sandbox.run(0)
    assert rc == 3 and out["done"] is False and len(sandbox.gw.chat_requests) == 1
    assert out["summary"] == f"model call rejected ({status})"
    assert leak not in json.dumps(out) and leak not in err


def test_advisory_budget_exits_4_after_the_call(sandbox):
    sandbox.env["AGENT_TOKENS_PER_SESSION"] = "10"
    sandbox.gw.chat_replies = [(200, chat_response(tool_calls=[("boom", {})], usage=(8, 4)))]
    rc, out, _ = sandbox.run(0)
    assert rc == 4 and out["done"] is False and sandbox.saved()["usage"] == 12


def test_gateway_with_another_ca_is_refused(sandbox, tmp_path):
    (tmp_path / "other").mkdir()
    other, _, _ = make_ca(tmp_path / "other")
    sandbox.env["AGENT_GATEWAY_CA"] = str(other)
    rc, out, err = sandbox.run(0)
    assert rc == 1 and out is None and "unexpected APIConnectionError" in err  # unknown outcome
    assert sandbox.gw.token_requests == []


# In-process units


def test_clip_keeps_valid_json_and_bounds():
    v = step.bounded({"a": "x" * 100_000, "b": list(range(100_000))}, 65536)
    assert len(json.dumps(v)) <= 65536
    assert step.bounded(float("nan"), 100) == "nan"


def test_trim_context_terminates_when_tool_results_are_already_dropped():
    big = "x" * (step.MAX_CONTEXT_BYTES + 1)
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": big},
        {"role": "tool", "content": "r"},
    ]
    assert step.trim_context(msgs)[2]["content"] == step.DROPPED


def test_emit_bounds_and_redacts(capsys):
    from tests.fakes import agent_token

    with pytest.raises(SystemExit) as e:
        step.emit(
            {
                "boundary": 1,
                "kind": "tool",
                "tool": "t" * 10_000,
                "usage": None,
                "summary": f"Bearer {agent_token()} " + "é" * 10_000,
            },
            0,
        )
    out = json.loads(capsys.readouterr().out)
    assert e.value.code == 0 and out["done"] is False
    assert len(out["tool"]) == 128 and len(out["summary"]) == 512
    assert_redacted(out["summary"])


def test_remote_write_tools_are_not_admitted():
    async def delete_pod(name):
        """Delete."""

    with pytest.raises(ValueError, match="not admitted"):
        Tool(delete_pod, "remote_write")


def test_sync_tools_are_rejected():
    def sync_tool():
        """Sync."""

    with pytest.raises(ValueError, match="async"):
        Tool(sync_tool, "workspace_read")


# --- model-free agents: `decide` stands where the model would ---------------------------------


@pytest.fixture
def free(sandbox):
    make_decide_app(sandbox.root / "app")
    return sandbox


def test_model_free_session_two_tool_calls_then_completion(free):
    task = {"mode": "ok", "pod": "web-1"}
    rc, out, _ = free.run(0, task)
    assert (rc, out["kind"], out["tool"], out["usage"], out["done"]) == (
        0,
        "tool",
        None,
        None,
        False,
    )
    assert out["summary"] == "decided to call get_pod"
    call = free.saved()["messages"][-1]
    assert call["role"] == "assistant" and call["tool_calls"][0]["function"]["name"] == "get_pod"

    rc, out, _ = free.run(1, task)
    assert (rc, out["kind"], out["tool"]) == (0, "tool", "get_pod")
    assert (free.workspace / "pod-web-1").exists()

    rc, out, _ = free.run(2, task)
    assert (rc, out["tool"], out["summary"]) == (0, None, "decided to call write_report")
    rc, out, _ = free.run(3, task)
    assert (rc, out["tool"]) == (0, "write_report")
    assert (free.workspace / "report.md").read_text() == "saw web-1"

    rc, out, _ = free.run(4, task)
    assert (rc, out["kind"], out["done"], out["summary"], out["usage"]) == (
        2,
        "tool",
        True,
        "reported on web-1",
        None,
    )
    assert free.saved()["next"] == 5
    assert free.gw.chat_requests == [] and free.gw.token_requests == []  # no model, no token
    assert_redacted(*free.outputs)


@pytest.mark.parametrize(
    "mode,message",
    [
        ("raise", "decide raised RuntimeError"),
        ("wrong-type", "decide returned dict, not a ToolCall or a Done"),
        ("unknown-tool", "named a tool the agent does not have (delete_everything)"),
        ("bad-arguments", "arguments for get_pod are not plain JSON: a value is not a plain"),
        ("bad-summary", "Done.summary must be a string"),
    ],
)
def test_decide_failures_are_agent_errors_that_do_not_echo_the_task(free, mode, message):
    rc, out, err = free.run(0, {"mode": mode, "secret": "task-secret-value-9f3"})
    assert rc == 3 and out["done"] is False and message in out["summary"]
    assert out["summary"].startswith("agent error: ")
    assert "task-secret-value-9f3" not in out["summary"] + err


@pytest.mark.parametrize(
    "mode,message",
    [
        ("loud-summary", "Done.summary must be a string"),
        ("loud-done", "decide returned LoudDone, not a ToolCall or a Done"),
        ("loud-name", "decide named a tool the agent does not have"),
        ("loud-arguments", "arguments for get_pod are not a JSON object"),
        ("keyboard-interrupt", "decide raised KeyboardInterrupt"),
        ("base-exception", "decide raised Weird"),
        ("system-exit", "decide raised SystemExit"),
    ],
)
def test_hostile_decisions_and_base_exceptions_are_agent_errors(free, mode, message):
    rc, out, err = free.run(0, {"mode": mode, "secret": "task-secret-value-9f3"})
    assert rc == 3 and out is not None and message in out["summary"]
    for text in (json.dumps(out), err, *free.outputs):
        assert "task-secret-value-9f3" not in text and "hostile-text-4d1" not in text


@pytest.mark.parametrize(
    "mode,message",
    [
        ("raising-name-exception", "decide raised E"),
        ("odd-name-exception", "decide raised E"),
        ("raising-name-return", "decide returned R, not a ToolCall or a Done"),
        ("odd-name-return", "decide returned R, not a ToolCall or a Done"),
        ("odd-name-tool", "decide named a tool the agent does not have (N)"),
    ],
)
def test_a_class_whose_name_cannot_be_read_still_ends_in_exit_3(free, mode, message):
    rc, out, err = free.run(0, {"mode": mode})
    assert rc == 3 and out is not None and message in out["summary"]
    assert "hostile-text-4d1" not in json.dumps(out) + err


def test_output_printed_by_decide_goes_to_stderr_not_the_record(free):
    rc, text, err = free.raw(
        b"%d\n%s"
        % (len(body := json.dumps({"boundary": 0, "task": {"mode": "prints"}}).encode()), body)
    )
    assert rc == 2
    assert json.loads(text)["summary"] == "quiet"  # the whole of stdout is one record
    assert "noise from decide" in err


@pytest.mark.parametrize(
    "mode",
    ["sub-dict", "sub-list", "sub-str"],
)
def test_container_and_leaf_subclasses_in_arguments_are_refused(free, mode):
    rc, out, _ = free.run(0, {"mode": mode})
    assert rc == 3 and "not plain JSON" in out["summary"]
    assert all(not m.get("tool_calls") for m in free.saved()["messages"])


@pytest.mark.parametrize(
    "mode,message",
    [
        ("int-key", "not plain JSON: an object key is not a string"),
        ("nested-int-key", "not plain JSON: an object key is not a string"),
        ("nan", "are not a JSON object"),
        ("infinity", "are not a JSON object"),
        ("huge", "arguments for get_pod are 30000012 bytes as JSON; the limit is 65536"),
    ],
)
def test_arguments_are_strict_json_within_the_tool_result_bound(free, mode, message):
    rc, out, _ = free.run(0, {"mode": mode, "secret": "s"})
    assert rc == 3 and message in out["summary"]
    assert all(not m.get("tool_calls") for m in free.saved()["messages"])


def test_arguments_at_the_bound_are_accepted_and_one_over_is_not():
    for extra, expected in ((0, 0), (1, 3)):
        overhead = len(json.dumps({"name": ""}))
        arguments = {"name": "x" * (step.MAX_TOOL_RESULT - overhead + extra)}
        state, out = {"messages": []}, {"boundary": 0}
        decide = lambda task, results, a=arguments: ToolCall("get_pod", a)
        tools = {"get_pod": object()}
        assert step.run_decide(state, {}, tools, decide, out) == expected


def test_build_agent_accepts_a_model_free_manifest_without_decide(sandbox, monkeypatch):
    """Conformance fixtures call build_agent from their own drivers and image checks."""
    module = DECIDE_MODULE.replace('"decide": decide', '"extra": 1')
    make_decide_app(sandbox.root / "app", module=module)
    monkeypatch.setenv("AGENT_APP_DIR", str(sandbox.root / "app"))
    monkeypatch.setenv("AGENT_SANDBOX_DIR", str(sandbox.root / "sandbox"))
    monkeypatch.syspath_prepend(str(sandbox.root / "app"))
    built = step.build_agent(step.load_manifest())
    assert len(built) == 2 and set(built[1]) == {"get_pod", "write_report"}
    with pytest.raises(ValueError, match="must also return a decide"):
        step.create(step.load_manifest())


def test_async_decide_is_an_agent_error(sandbox):
    module = DECIDE_MODULE.replace("def decide(", "async def decide(")
    make_decide_app(sandbox.root / "app", module=module)
    rc, out, _ = sandbox.run(0, {"mode": "ok", "pod": "p"})
    assert rc == 3 and "plain function" in out["summary"]


def test_model_free_manifest_without_decide_exits_3(sandbox):
    module = DECIDE_MODULE.replace('"decide": decide', '"extra": 1')
    make_decide_app(sandbox.root / "app", module=module)
    rc, out, _ = sandbox.run(0, {"mode": "ok", "pod": "p"})
    assert (
        rc == 3
        and "model: null" in out["summary"]
        and "must also return a decide" in out["summary"]
    )


def test_model_backed_manifest_with_decide_exits_3(sandbox):
    make_decide_app(sandbox.root / "app", {**MODEL_FREE_MANIFEST, "model": MANIFEST["model"]})
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and "declares a model" in out["summary"] and "remove" in out["summary"]
    assert sandbox.gw.chat_requests == []


def test_listed_skills_reach_the_model_as_descriptions_and_two_tools(sandbox):
    """skills.md 8.2 and 8.3 through the real process: the prompt and the tool list."""
    from tests.test_skill_tools import write_lock, write_skill

    app = sandbox.root / "app"
    write_skill(app, "notes", "Takes notes.", "NOTES-BODY")
    write_lock(app, ["notes"])
    make_app(app, {**MANIFEST, "skills": ["notes"]})
    sandbox.gw.chat_replies = [(200, chat_response("done"))]
    rc, out, _ = sandbox.run(0)
    assert rc == 2
    body = sandbox.gw.chat_requests[0]["body"]
    names = [t["function"]["name"] for t in body["tools"]]
    assert names == [t["name"] for t in MANIFEST["tools"]] + ["skill_use", "skill_file"]
    assert body["messages"][0]["content"].endswith("\n- notes: Takes notes.")
    assert "NOTES-BODY" not in json.dumps(body)
    assert "script_run" not in out


def test_an_agent_without_skills_gets_no_skill_tools_or_prompt(sandbox):
    sandbox.gw.chat_replies = [(200, chat_response("done"))]
    sandbox.run(0)
    body = sandbox.gw.chat_requests[0]["body"]
    assert [t["function"]["name"] for t in body["tools"]] == [t["name"] for t in MANIFEST["tools"]]
    assert body["messages"][0]["content"] == "You are a test agent."


@pytest.mark.parametrize("skills", [[], ["notes"]])
def test_a_call_of_skill_run_where_it_is_not_offered_is_recorded_as_refused(sandbox, skills):
    """skills.md 10: every skill_run boundary carries a record, so the runner can read it."""
    from tests.test_skill_tools import write_lock, write_skill

    app = sandbox.root / "app"
    if skills:
        write_skill(app, "notes", "Takes notes.", "NOTES-BODY")
        write_lock(app, skills)
        make_app(app, {**MANIFEST, "skills": skills})
    sandbox.seed(tool_call_state("skill_run", {"skill": "notes", "script": "scripts/x.py"}))
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and out["tool"] == "skill_run"
    record = out["script_run"]
    assert record["refused"] == "not_offered" and record["argument_count"] == 0
    assert (record["skill"], record["script"], record["digest"]) == (None, None, None)


SHOW = "import os, sys\nprint(sys.argv[1:], sorted(os.environ), os.getcwd())\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the launcher needs /proc")
def test_a_granted_step_runs_a_skill_script_and_records_it(sandbox):
    """skills.md 8 to 10 in one real step: the tool, the launcher, its supervisor, a script."""
    from tests.test_skill_tools import write_lock, write_skill

    app = sandbox.root / "app"
    write_skill(app, "row-count", "Counts rows.", "BODY", scripts=True)
    (app / "skills" / "row-count" / "scripts" / "count.py").write_text(SHOW)
    write_lock(app, ["row-count"])
    make_app(app, {**MANIFEST, "skills": ["row-count"]})
    sandbox.workspace.mkdir(parents=True, exist_ok=True)
    sandbox.env["AGENT_EFFECTS"] = "sandbox_execute"
    arguments = ["a b", "$(id)"]
    call = {"skill": "row-count", "script": "scripts/count.py", "arguments": arguments}
    sandbox.seed(tool_call_state("skill_run", call))
    rc, out, err = sandbox.run(0)
    assert rc == 0, err
    record = out["script_run"]
    assert record.pop("duration_ms") >= 0
    assert record == {
        "skill": "row-count",
        "script": "scripts/count.py",
        "digest": json.loads((app / "skills.lock").read_text())["skills"][0]["digest"],
        "argument_count": 2,
        "arguments_sha256": hashlib.sha256(
            json.dumps(arguments, separators=(",", ":")).encode()
        ).hexdigest(),
        "exit_status": 0,
        "limits_hit": [],
        "refused": None,
    }
    result = json.loads(sandbox.saved()["messages"][-1]["content"])
    environment = ["HOME", "LANG", "PATH", "PYTHONDONTWRITEBYTECODE"]
    assert result["stdout"] == f"{arguments} {environment} {sandbox.workspace}\n"
    assert result["exit_status"] == 0 and result["stderr"] == ""


def test_a_step_without_the_effect_does_not_run_a_declared_script(sandbox):
    from tests.test_skill_tools import write_lock, write_skill

    app = sandbox.root / "app"
    write_skill(app, "row-count", "Counts rows.", "BODY", scripts=True)
    marker = sandbox.root / "ran"
    script = f"open({str(marker)!r}, 'w').close()\n"
    (app / "skills" / "row-count" / "scripts" / "count.py").write_text(script)
    write_lock(app, ["row-count"])
    make_app(app, {**MANIFEST, "skills": ["row-count"]})
    sandbox.workspace.mkdir(parents=True, exist_ok=True)
    call = {"skill": "row-count", "script": "scripts/count.py", "arguments": []}
    sandbox.seed(tool_call_state("skill_run", call))
    rc, out, _ = sandbox.run(0)
    assert rc == 3 and out["script_run"]["refused"] == "not_offered"
    assert not marker.exists()


# --- spec schema 2: the governance block, tool policy and the typed output ---------------------

SPEC_MODULE = '''
import asyncio
from dataclasses import dataclass
from typing import Literal

from agent_runtime import output
from agent_runtime.tools import Done, ToolCall, toolset


@dataclass(frozen=True)
class Verdict:
    status: Literal["ok", "bad"]
    notes: tuple[str, ...] = ()


def create_agent(ctx):
    (ctx.workspace.parent / "built").write_text(
        ctx.name + " " + ctx.metadata.execution_class + " " + ctx.metadata.governance_tier
    )

    async def slow(seconds):
        """Wait."""
        await asyncio.sleep(float(seconds))
        return {"waited": seconds}

    async def own_timeout():
        """Raise the timeout of something the tool itself called."""
        raise TimeoutError

    async def conclude(status):
        """Write the output."""
        if status == "raw":
            (ctx.workspace / "output.json").write_text('{"status": "unlisted-status-5b2"}')
            return {"path": "output.json"}
        return output.write(ctx.workspace, Verdict(status))

    def decide(task, results):
        if task.get("skip") or results:
            return Done("finished")
        return ToolCall("conclude", {"status": task["status"]})

    return {
        "tools": toolset("probe", "workspace_read", [slow, own_timeout], timeout_seconds=1)
        + toolset("reporting", "workspace_write", [conclude], timeout_seconds=5),
        "decide": decide,
    }
'''

SPEC_MANIFEST = {
    "schema_version": 2,
    "name": "conformance",
    "entrypoint": "fakeagent:create_agent",
    "instructions": "instructions/base.md",
    "model": None,
    "metadata": {
        "contract_version": 1,
        "execution_class": "durable",
        "governance_tier": "low",
        "data_classification": "internal",
    },
    "output": "fakeagent:Verdict",
    "tools": [
        {"name": "slow", "effect": "workspace_read", "toolset": "probe", "timeout_seconds": 1},
        {
            "name": "own_timeout",
            "effect": "workspace_read",
            "toolset": "probe",
            "timeout_seconds": 1,
        },
        {
            "name": "conclude",
            "effect": "workspace_write",
            "toolset": "reporting",
            "timeout_seconds": 5,
        },
    ],
}

SPEC_METADATA = SPEC_MANIFEST["metadata"]


def spec_app(sandbox, **changes):
    make_decide_app(sandbox.root / "app", {**SPEC_MANIFEST, **changes}, SPEC_MODULE)
    return sandbox


def test_a_schema_2_session_completes_with_its_typed_output(sandbox):
    spec_app(sandbox)
    task = {"status": "ok"}
    assert sandbox.run(0, task)[0] == 0
    assert (sandbox.root / "sandbox" / "built").read_text() == "conformance durable low"
    rc, out, _ = sandbox.run(1, task)
    assert (rc, out["tool"]) == (0, "conclude")
    rc, out, _ = sandbox.run(2, task)
    assert (rc, out["done"], out["summary"]) == (2, True, "finished")
    assert json.loads((sandbox.workspace / "output.json").read_text()) == {
        "notes": [],
        "status": "ok",
    }


def test_a_session_that_ends_without_its_output_is_an_agent_error(sandbox):
    spec_app(sandbox)
    rc, out, _ = sandbox.run(0, {"skip": True})
    assert (rc, out["done"]) == (3, False)
    assert out["summary"] == (
        "agent error: the session ended without its output: output.json was not written"
    )


@pytest.mark.parametrize(
    ("status", "says"),
    [
        ("raw", "output.status must be one of the values its type lists"),  # written around write
        ("wrong", "output.json was not written"),  # `write` refused it, so nothing was written
    ],
)
def test_a_session_whose_output_is_not_its_type_is_an_agent_error(sandbox, status, says):
    spec_app(sandbox)
    task = {"status": status}
    assert sandbox.run(0, task)[0] == 0
    assert sandbox.run(1, task)[0] == 0
    rc, out, _ = sandbox.run(2, task)
    assert rc == 3 and out["summary"].endswith(says)
    assert "unlisted-status-5b2" not in "".join(sandbox.outputs)


def test_an_agent_that_declares_no_output_completes_without_one(sandbox):
    manifest = {k: v for k, v in SPEC_MANIFEST.items() if k != "output"}
    make_decide_app(sandbox.root / "app", manifest, SPEC_MODULE)
    assert sandbox.run(0, {"skip": True})[0] == 2


def test_a_tool_is_cancelled_at_its_timeout_and_the_model_is_told(sandbox):
    spec_app(sandbox)
    sandbox.seed(tool_call_state("slow", {"seconds": "20"}))
    rc, out, _ = sandbox.run(0, timeout=15)
    assert (rc, out["tool"]) == (0, "slow")
    assert json.loads(sandbox.saved()["messages"][-1]["content"]) == {"error": "timeout"}


def test_a_timeout_the_tool_raises_itself_is_its_own_error(sandbox):
    spec_app(sandbox)
    sandbox.seed(tool_call_state("own_timeout", {}))
    assert sandbox.run(0)[0] == 0
    assert json.loads(sandbox.saved()["messages"][-1]["content"]) == {"error": "TimeoutError"}


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"metadata": None}, "metadata is missing"),
        ({"metadata": {**SPEC_METADATA, "execution_class": "human_governed"}}, "not offered"),
        ({"metadata": {**SPEC_METADATA, "execution_class": "ephemeral"}}, "at least durable"),
        ({"metadata": {**SPEC_METADATA, "governance_tier": "none"}}, "governance_tier"),
        ({"toolsets": {}}, "toolsets is not a field of the spec"),
    ],
)
def test_an_incomplete_spec_is_an_agent_error_before_any_agent_code_runs(sandbox, changes, says):
    spec_app(sandbox, **changes)
    rc, out, _ = sandbox.run(0, {"skip": True})
    assert rc == 3 and out["summary"].startswith("agent error: SpecError:")
    assert says in out["summary"]
    assert not (sandbox.root / "sandbox" / "built").exists()


def test_a_tool_whose_code_and_manifest_disagree_on_policy_is_an_agent_error(sandbox):
    tools = [dict(t) for t in SPEC_MANIFEST["tools"]]
    tools[0]["timeout_seconds"] = 2
    spec_app(sandbox, tools=tools)
    rc, out, _ = sandbox.run(0, {"skip": True})
    assert rc == 3 and "the policy of the tool slow does not match its manifest" in out["summary"]


@pytest.mark.parametrize("reference", ["fakeagent:Missing", "fakeagent:create_agent"])
def test_an_output_type_that_is_not_one_is_an_agent_error_at_the_first_boundary(sandbox, reference):
    spec_app(sandbox, output=reference)
    rc, out, _ = sandbox.run(0, {"status": "ok"})
    assert rc == 3 and "OutputError" in out["summary"]


def test_a_schema_1_agent_is_built_with_the_same_context_and_no_metadata(sandbox, monkeypatch):
    manifest = {**MANIFEST, "entrypoint": "ctxagent:create_agent", "tools": []}
    make_app(sandbox.root / "app", manifest)
    (sandbox.root / "app" / "ctxagent.py").write_text(
        "SEEN = []\n\ndef create_agent(ctx):\n    SEEN.append(ctx)\n    return {'tools': []}\n"
    )
    monkeypatch.setenv("AGENT_APP_DIR", str(sandbox.root / "app"))
    monkeypatch.setenv("AGENT_SANDBOX_DIR", str(sandbox.root / "sandbox"))
    monkeypatch.syspath_prepend(str(sandbox.root / "app"))
    assert step.build_agent(manifest) == ("You are a test agent.", {})
    ctx = sys.modules["ctxagent"].SEEN[-1]
    assert (type(ctx).__name__, ctx.name, ctx.metadata) == ("Context", "conformance", None)
    assert ctx.instructions == "You are a test agent."
    assert ctx.workspace == sandbox.root / "sandbox" / "workspace"
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.workspace = sandbox.root
