"""One boundary: load state, call the model or one tool, persist state, print the result
(spec 10.4, 11.8).

A model-free agent (manifest `model: null`) returns a `decide` function from `create_agent`; at
each boundary where a model would be called, `decide(task, results)` is called instead and
returns a ToolCall or a Done. Everything after that is shared: the tool runs on the next boundary.

Exit codes: 0 success; 2 completion (done: true); 3 agent error (terminal); 4 budget
(advisory counter, or a 429 from the gateway); 5 protocol error. Anything else, such as an
uncaught exception (1), is an unknown outcome for the runner.
"""

import asyncio
import contextlib
import importlib
import inspect
import json
import math
import os
import pathlib
import re
import sys
import time

import yaml

from agent_runtime import confine, spec
from agent_runtime import output as typed_output
from agent_runtime.context import Context
from agent_runtime.identity import sandbox_dir, state_dir, write_private
from agent_runtime.skills import launcher
from agent_runtime.skills import tools as skill_tools
from agent_runtime.tools import (
    AUTHOR_EFFECTS,
    RESERVED_NAMES,
    Done,
    Tool,
    ToolCall,
    ToolResult,
)

MAX_INPUT = 65536
MAX_OUTPUT = 65536
MAX_TOOL_RESULT = 65536
MAX_CONTEXT_BYTES = 200_000  # context management: oldest tool results are dropped first
MAX_SUMMARY = 512
DROPPED = "[dropped for context size]"
HEADER = re.compile(rb"^[0-9]{1,6}\r?\n$")
SECRET = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|Bearer [A-Za-z0-9._~+/=-]{20,}")


class ProtocolError(Exception):
    pass


def app_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("AGENT_APP_DIR", "/app"))


def advisory_budget() -> int:
    return int(os.environ.get("AGENT_TOKENS_PER_SESSION", "200000"))  # the APS enforces


def read_request(stream) -> dict:
    """Length-prefixed input: a decimal byte count line, then exactly that many bytes.
    Never waits for EOF: it reads the header line, then exactly n bytes."""
    header = stream.readline(16)
    if not HEADER.match(header):
        raise ProtocolError("bad length header")
    n = int(header)
    if not 0 < n <= MAX_INPUT:
        raise ProtocolError("length out of range")
    body = stream.read(n)
    if len(body) != n:
        raise ProtocolError("short body")
    try:
        req = json.loads(body.decode("utf-8"))
    except ValueError:
        raise ProtocolError("invalid JSON") from None
    if not isinstance(req, dict) or "task" not in req:
        raise ProtocolError("request is not an object with a task")
    b = req.get("boundary")
    if type(b) is not int or not 0 <= b < 1_000_000:
        raise ProtocolError("bad boundary")
    return req


def clip(value, limit: int, items: int | None = None, depth: int = 0):
    """Truncate a structure leaf by leaf before serialization, so the result is always valid
    JSON: strings to `limit` bytes, containers to `items` entries, nesting to 32 levels."""
    if isinstance(value, str):
        b = value.encode()
        return value if len(b) <= limit else b[:limit].decode("utf-8", "ignore") + "...[truncated]"
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if depth >= 32:
        return "[nested]"
    if isinstance(value, dict):
        entries = list(value.items())
        kept = entries if items is None else entries[:items]
        out = {clip(str(k), 256): clip(v, limit, items, depth + 1) for k, v in kept}
        if len(kept) < len(entries):
            out["...[truncated]"] = f"{len(entries) - len(kept)} more keys"
        return out
    if isinstance(value, list | tuple):
        kept = value if items is None else value[:items]
        out = [clip(v, limit, items, depth + 1) for v in kept]
        if len(kept) < len(value):
            out.append(f"...[{len(value) - len(kept)} more items]")
        return out
    return clip(str(value), limit)


def bounded(value, max_bytes: int, widest: int = 16384):
    """The least-truncated form of `value` whose JSON fits in `max_bytes`. `widest` is the
    longest string kept at the first try."""
    for limit, items in ((widest, None), (4096, 256), (1024, 64), (256, 16), (64, 4)):
        v = clip(value, limit, items)
        if len(json.dumps(v)) <= max_bytes:
            return v
    return {"truncated": True}


def short(text, n: int = MAX_SUMMARY) -> str:
    text = SECRET.sub("[redacted]", str(text))
    return text if len(text) <= n else text[: n - 3] + "..."


def load_manifest() -> dict:
    with open(app_dir() / "agent.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_agent(manifest: dict):
    """Import the agent and check its tools match the manifest exactly. Errors are agent
    errors. Returns (instructions, tools). This is the contract conformance fixtures call
    from their own step drivers and image checks: it knows nothing about `decide`."""
    return load_agent(manifest)[:2]


def load_agent(manifest: dict):
    """`build_agent`, also returning what `create_agent` gave for `decide` (None when it
    gave none), with no opinion on whether the manifest and the code agree about it."""
    spec.validate(manifest)  # schema 2: a complete Agent Spec, before any agent code runs
    current = spec.is_current(manifest)
    app = app_dir().resolve()
    module, _, factory = manifest["entrypoint"].partition(":")
    path = (app / manifest["instructions"]).resolve()
    if not path.is_relative_to(app):
        raise ValueError("instructions outside the app directory")
    instructions = path.read_text(encoding="utf-8")
    declared = {t["name"]: t["effect"] for t in manifest["tools"]}
    if len(declared) != len(manifest["tools"]) or not set(declared.values()) <= AUTHOR_EFFECTS:
        raise ValueError("manifest tools are duplicated or not admitted")
    if set(declared) & set(RESERVED_NAMES):
        raise ValueError("a manifest tool has a name the runtime keeps for skills")
    from agent_runtime.mcp import call_tool

    if str(app) not in sys.path:
        sys.path.insert(1, str(app))
    ctx = Context(
        workspace=sandbox_dir() / "workspace",
        instructions=instructions,
        mcp=call_tool,
        name=str(manifest.get("name") or ""),
        metadata=spec.metadata(manifest),
    )
    agent = getattr(importlib.import_module(module), factory)(ctx)
    listed = agent["tools"]
    if not all(isinstance(t, Tool) for t in listed):
        raise ValueError("tools must be Tool instances")
    tools = {t.fn.__name__: t for t in listed}
    if len(tools) != len(listed) or {n: t.effect for n, t in tools.items()} != declared:
        raise ValueError("the image's tools do not match its manifest")
    if current:
        # The whole policy, not the effect alone: the manifest is what the release pins and
        # a reviewer reads, so the code may not run a tool under another toolset or timeout.
        stated = {t["name"]: {k: v for k, v in t.items() if k != "name"} for t in manifest["tools"]}
        for name, tool in tools.items():
            if {k: v for k, v in tool.policy().items() if k != "name"} != stated[name]:
                raise ValueError(f"the policy of the tool {name} does not match its manifest")
        if manifest.get("output") is not None:
            typed_output.resolve(manifest["output"])
    decide = agent.get("decide")
    return instructions, tools, decide


def create(manifest: dict):
    """`load_agent` for the path that runs an ordinary agent's boundary: the agent must
    have a `decide` exactly when the manifest declares no model. Returns (instructions,
    tools, decide), decide being None for a model-backed agent. Errors are agent errors."""
    instructions, tools, decide = load_agent(manifest)
    if manifest.get("model") is None and decide is None:
        raise ValueError(
            "agent.yaml declares model: null, so create_agent must also return a decide "
            'function; add `"decide": decide` to what it returns, or declare a model'
        )
    if manifest.get("model") is not None and decide is not None:
        raise ValueError(
            "create_agent returns a decide function but agent.yaml declares a model; remove "
            "`decide` from what it returns, or declare model: null (and capabilities.models: [])"
        )
    if decide is not None and not callable(decide):
        raise ValueError("decide must be callable")
    return instructions, tools, decide


def schema(tool: Tool) -> dict:
    if tool.fn.__name__ in skill_tools.SCHEMAS:  # the runtime's own tools state their schemas
        return skill_tools.SCHEMAS[tool.fn.__name__]
    sig = inspect.signature(tool.fn)
    props = {n: {"type": "string"} for n in sig.parameters}  # string-typed in this profile
    required = [n for n, p in sig.parameters.items() if p.default is p.empty]
    return {
        "type": "function",
        "function": {
            "name": tool.fn.__name__,
            "description": tool.fn.__doc__.strip(),
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


def trim_context(messages: list) -> list:
    """Drop the oldest tool results (never the system or first user message) until it fits."""
    while len(json.dumps(messages).encode()) > MAX_CONTEXT_BYTES:
        idx = next(
            (
                i
                for i, m in enumerate(messages)
                if i > 1 and m["role"] == "tool" and m["content"] != DROPPED
            ),
            None,
        )
        if idx is None:
            break
        messages[idx] = {**messages[idx], "content": DROPPED}
    return messages


def emit(out: dict, rc: int):
    """Print one JSON document of at most 64 KiB and exit. done is true exactly when rc is 2."""
    out["done"] = rc == 2
    out["summary"] = short(out.get("summary") or "")
    if out.get("tool") is not None:
        out["tool"] = short(out["tool"], 128)
    data = json.dumps(out)  # ASCII-only, so characters are bytes
    if len(data) > MAX_OUTPUT:  # unreachable with the bounds above; never print a cut document
        data = json.dumps({**out, "summary": "output too large", "tool": None})
    sys.stdout.write(data)
    sys.stdout.flush()
    sys.exit(rc)


class ToolTimeout(Exception):
    """A tool ran past the `timeout_seconds` of its policy and was cancelled."""


async def call_within(tool: Tool, args: dict):
    """Call the tool, cancelled at its policy's timeout. A tool that states none runs for as
    long as its boundary does. Cancellation reaches a tool where it awaits, so one that
    blocks without awaiting is still ended by the boundary's own deadline."""
    if tool.timeout_seconds is None:
        return await tool.fn(**args)
    try:
        async with asyncio.timeout(tool.timeout_seconds) as scope:
            return await tool.fn(**args)
    except TimeoutError:
        if scope.expired():
            raise ToolTimeout from None
        raise  # the tool's own timeout, which is its own error


def run_tool(call: dict, tools: dict) -> tuple[str, object, int]:
    from agent_runtime.gateway import BudgetExhausted, PolicyDenied

    fn = call.get("function") or {}
    name = str(fn.get("name"))
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        args = None
    if name == "skill_run" and name in tools and not isinstance(args, dict):
        args = {}  # still a recorded call, refused by the launcher
    if name not in tools or not isinstance(args, dict):
        return name, {"error": "unknown tool or bad arguments"}, 3
    try:
        return name, asyncio.run(call_within(tools[name], args)), 0
    except ToolTimeout:  # the tool's own policy: data for the model, which may try again
        return name, {"error": "timeout"}, 0
    except launcher.LauncherFailure:  # a script's processes may remain: the sandbox is replaced
        return name, {"error": "launcher_failure"}, 6
    except BudgetExhausted:
        return name, {"error": "budget_exhausted"}, 4
    except PolicyDenied:  # a policy decision: terminal for this call, reported to the model
        return name, {"error": "policy_denied"}, 0
    except Exception as e:  # noqa: BLE001 - tool errors are data for the model, not a crash
        return name, {"error": type(e).__name__}, 0


def run_model(state: dict, manifest: dict, tools: dict, out: dict) -> int:
    import openai

    from agent_runtime.models import chat_client

    state["messages"] = trim_context(state["messages"])
    model = manifest["model"]
    try:
        resp = chat_client().chat.completions.create(
            model=model["name"],
            messages=state["messages"],
            tools=[schema(t) for t in tools.values()],
            tool_choice="auto",
            max_tokens=model.get("max_tokens", 1024),
            temperature=model.get("temperature", 0),
            parallel_tool_calls=False,
        )
    except openai.RateLimitError:
        out["summary"] = "budget exhausted (429)"
        return 4
    except (openai.PermissionDeniedError, openai.AuthenticationError) as e:
        out["summary"] = f"model call refused ({e.status_code})"
        return 3
    except (openai.BadRequestError, openai.NotFoundError, openai.UnprocessableEntityError) as e:
        # Rejected as malformed: the same request is rejected every time, so a replay on a
        # fresh sandbox cannot help. Only the status is kept; the message may hold the request.
        out["summary"] = f"model call rejected ({e.status_code})"
        return 3
    choice = resp.choices[0]
    msg = {"role": "assistant", "content": choice.message.content or ""}
    calls = [tc for tc in choice.message.tool_calls or [] if getattr(tc, "function", None)]
    if calls:  # only the first tool call is ever executed
        tc = calls[0]
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
        ]
    state["messages"].append(msg)
    usage = resp.usage
    prompt = (usage.prompt_tokens or 0) if usage else 0
    completion = (usage.completion_tokens or 0) if usage else 0
    state["usage"] += prompt + completion
    out.update(
        kind="model",
        usage={"input_tokens": prompt, "output_tokens": completion},
        summary=choice.message.content or "tool call",
    )
    if not calls:
        return 2
    if state["usage"] > advisory_budget():
        return 4  # advisory: the trusted limit is the gateway's
    return 0


def tool_history(messages: list) -> list[ToolResult]:
    """The tool calls made so far, in order, read back from the session state."""
    history, pending = [], None
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            pending = m["tool_calls"][0]["function"]
        elif m["role"] == "tool" and pending is not None:
            history.append(
                ToolResult(
                    pending["name"],
                    json.loads(pending["arguments"] or "{}"),
                    json.loads(m["content"]),
                )
            )
            pending = None
    return history


class Refused(Exception):
    """`decide` answered with something the SDK will not run; the message is the agent error."""


_TYPE_NAME = type.__dict__["__name__"]


def class_name(obj) -> str:
    """The name of `obj`'s class for a message, read from the type object itself, so no
    metaclass attribute lookup and no agent code runs. Only an exact `str` is used, clipped;
    anything else, or any failure, gives a fixed word. It cannot raise."""
    try:
        name = _TYPE_NAME.__get__(type(obj))
        return short(name, 64) if type(name) is str else "object"
    except BaseException:  # noqa: BLE001 - naming a class must never be what fails
        return "object"


def strict_keys(value, depth: int = 0) -> None:
    """Raise unless `value` is plain JSON as the SDK defines it: exactly dict (with `str`
    keys only), list or tuple containers, and exactly str, int, float, bool or None leaves.
    Subclasses are refused at every depth, since they are not inspected by what they claim."""
    if depth > 64:
        raise Refused("nested too deeply")
    kind = type(value)
    if kind is dict:
        for k, v in value.items():
            if type(k) is not str:
                raise Refused("an object key is not a string")
            strict_keys(v, depth + 1)
    elif kind in (list, tuple):
        for v in value:
            strict_keys(v, depth + 1)
    elif kind not in (str, int, float, bool, type(None)):
        raise Refused("a value is not a plain JSON type")


def decision_of(decision, tools: dict) -> tuple:
    """Read what `decide` returned, once: ("done", summary) or ("call", name, arguments as
    JSON). Only the exact classes and built-in types are used, so nothing of the agent's own
    runs while its answer is read. Raises Refused with the agent error's message."""
    if type(decision) is Done:
        summary = decision.summary
        if type(summary) is not str:
            raise Refused("Done.summary must be a string")
        return ("done", summary)
    if type(decision) is not ToolCall:
        raise Refused(f"decide returned {class_name(decision)}, not a ToolCall or a Done")
    name, arguments = decision.name, decision.arguments
    if type(name) is not str or name not in tools:
        raise Refused(
            "decide named a tool the agent does not have "
            f"({short(name, 64) if type(name) is str else class_name(name)}); "
            f"its tools are {', '.join(sorted(tools))}"
        )
    try:
        if type(arguments) is not dict:
            raise TypeError
        strict_keys(arguments)
        data = json.dumps(arguments, allow_nan=False)
    except Refused as e:
        raise Refused(f"the arguments for {name} are not plain JSON: {e}") from None
    except Exception:  # noqa: BLE001 - nothing in the arguments is trusted, even to fail well
        raise Refused(f"the arguments for {name} are not a JSON object") from None
    if len(data) > MAX_TOOL_RESULT:  # ASCII-only, so characters are bytes
        raise Refused(
            f"the arguments for {name} are {len(data)} bytes as JSON; the limit is "
            f"{MAX_TOOL_RESULT}"
        )
    return ("call", name, data)


def run_decide(state: dict, task, tools: dict, decide, out: dict) -> int:
    """The boundary where a model-backed agent would call the model: ask `decide` instead and
    record its answer in the shape the model's reply takes, so the next boundary runs the
    tool through `run_tool` and completion is the same exit 2. No model call, so no usage;
    the record is a `tool` boundary with no tool, which the runner already accepts. Anything
    that goes wrong with `decide` or its answer, SystemExit and KeyboardInterrupt from agent
    code included, is an agent error naming the problem and never the task or the exception's
    text, which may hold either. The SDK's own exit is `emit`, which the caller makes."""
    out.update(kind="tool", usage=None)
    try:
        results = tool_history(state["messages"])
        with contextlib.redirect_stdout(sys.stderr):  # stdout carries the one record, only
            decision = decide(task, results)
        if inspect.isawaitable(decision):
            if inspect.iscoroutine(decision):
                decision.close()
            out["summary"] = "agent error: decide must be a plain function, not async"
            return 3
    except BaseException as e:  # noqa: BLE001 - whatever decide raises is an agent error
        out["summary"] = f"agent error: decide raised {class_name(e)}"
        return 3
    try:
        kind, *rest = decision_of(decision, tools)
    except Refused as e:
        out["summary"] = f"agent error: {e}"
        return 3
    except BaseException as e:  # noqa: BLE001 - reading the answer ran agent code and failed
        out["summary"] = f"agent error: decide's answer could not be read ({class_name(e)})"
        return 3
    if kind == "done":
        state["messages"].append({"role": "assistant", "content": rest[0]})
        out["summary"] = rest[0]
        return 2
    name, arguments = rest
    call = {"name": name, "arguments": arguments}
    state["messages"].append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": f"decide_{out['boundary']}", "type": "function", "function": call}
            ],
        }
    )
    out["summary"] = f"decided to call {name}"
    return 0


def main() -> None:
    confine.apply()
    try:
        req = read_request(sys.stdin.buffer)
    except ProtocolError as e:
        print(f"agent_runtime.step: {e}", file=sys.stderr)
        sys.exit(5)
    n = req["boundary"]
    out = {
        "boundary": n,
        "kind": "model",
        "done": False,
        "tool": None,
        "usage": None,
        "summary": "",
    }
    sdir = state_dir()
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (sandbox_dir() / "workspace").mkdir(parents=True, exist_ok=True)
    state_file = sdir / "state.json"
    if state_file.exists():
        state = json.loads(state_file.read_text(encoding="utf-8"))
    else:
        state = {"messages": [], "usage": 0, "next": 0}
    if state["next"] != n:
        emit({**out, "summary": "boundary mismatch"}, 5)
    try:
        manifest = load_manifest()
        instructions, tools, decide = create(manifest)
        skills = skill_tools.load(app_dir(), manifest)
        builtin = None
        if skills:
            builtin = skill_tools.SkillTools(
                app_dir(),
                sandbox_dir() / "workspace",
                skills,
                os.environ.get("AGENT_EFFECTS", ""),
            )
            tools = {**tools, **builtin.tools()}
            instructions = instructions.rstrip("\n") + skill_tools.prompt_section(skills)
    except Exception as e:  # noqa: BLE001 - any failure to build the agent is an agent error
        emit({**out, "summary": f"agent error: {type(e).__name__}: {short(e, 200)}"}, 3)
    if not state["messages"]:
        state["messages"] = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(req["task"])},
        ]
    (sdir / f"{n}.started").write_text(str(time.time()))
    last = state["messages"][-1]

    if last["role"] == "assistant" and last.get("tool_calls"):
        call = last["tool_calls"][0]
        name, result, rc = run_tool(call, tools)
        if rc == 6:  # nothing is kept: the runner replaces the sandbox and replays the boundary
            emit({**out, "kind": "tool", "tool": name, "summary": "launcher failure"}, 6)
        widest = MAX_TOOL_RESULT if name in skill_tools.SCHEMAS else 16384
        content = json.dumps(bounded(result, MAX_TOOL_RESULT, widest))  # valid JSON after cuts
        state["messages"].append(
            {"role": "tool", "tool_call_id": call.get("id"), "content": content}
        )
        keys = list(result)[:3] if isinstance(result, dict) else "ok"
        out.update(kind="tool", tool=name, summary=f"{name} -> {keys}")
        if name == "skill_run":  # every call is recorded, a call where it is not offered too
            record = builtin.script_run if name in tools else skill_tools.not_offered_record()
            if record is not None:  # None: the launcher raised, and the runner will say so
                out["script_run"] = record
    elif decide is not None:
        rc = run_decide(state, req["task"], tools, decide, out)
    else:
        rc = run_model(state, manifest, tools, out)

    if rc == 2 and spec.is_current(manifest) and manifest.get("output") is not None:
        # A session that declares a typed output completes only with a valid one.
        problem = typed_output.completion_problem(sandbox_dir() / "workspace", manifest["output"])
        if problem is not None:
            out["summary"] = f"agent error: the session ended without its output: {problem}"
            rc = 3

    state["next"] = n + 1
    write_private(state_file, json.dumps(state))  # atomic: a crash leaves the previous state
    (sdir / f"{n}.done").write_text(str(time.time()))
    emit(out, rc)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001 - unknown outcome; never print a message that may hold a token
        print(f"agent_runtime.step: unexpected {type(e).__name__}", file=sys.stderr)
        sys.exit(1)
