"""The manifest's `tools:` list is derived from the code, not written twice.

The code is where a tool and its policy are declared: its effect, and at spec schema 2 its
toolset and timeout. `agent.yaml` must list the same names and policies, because the
manifest is what a release hashes and what the SDK holds the image to. `zetra-agents
render` writes that list from the code and `render --check` fails when they differ, so the
list is never typed by hand.

Reading the code means importing it: each agent's factory is called once in a separate
process, in a throwaway copy of the image layout, with an MCP that refuses every call.
That needs the agent's dependencies installed (`just setup`).

Conformance fixtures (`layout.FIXTURES`) are not derived: their factories refuse to run
without the step driver their own image installs, and that image build already holds
their tools to the manifest.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from zetra_agents import structure, testing
from zetra_agents.layout import AgentDir

TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
EFFECT = re.compile(r"^[a-z_]{1,32}$")
TOOLS_KEY = re.compile(r"tools:(\s|$)")
TOOLSET = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")  # `agent_runtime.tools.TOOLSET`
# What a tool's policy holds besides its name, in the order the manifest lists it.
POLICY = ("effect", "toolset", "timeout_seconds")
# The SDK's build_agent without the manifest comparison, which is the thing being derived.
# The governance block is handed over as it is written, not validated: the tool list is
# read before the manifest states the tools' policies, since reading it is what writes them.
READER = """
import importlib, inspect, json, os, pathlib, sys
from agent_runtime import output as typed_output, spec
from agent_runtime.context import Context
app = pathlib.Path(os.environ["AGENT_APP_DIR"])
entrypoint, instructions, out, stated = sys.argv[1:5]
stated = json.loads(stated)
async def mcp(*args, **kwargs):
    raise RuntimeError("no MCP while the tool list is read")
sys.path.insert(1, str(app))
module, _, factory = entrypoint.partition(":")
block = stated["metadata"]
try:
    metadata = spec.Metadata(**{key: block[key] for key in spec.METADATA_KEYS})
except (KeyError, TypeError):
    metadata = None
ctx = Context(
    workspace=pathlib.Path(os.environ["AGENT_SANDBOX_DIR"]) / "workspace",
    instructions=(app / instructions).read_text(encoding="utf-8"),
    mcp=mcp,
    name=stated["name"],
    metadata=metadata,
)
agent = getattr(importlib.import_module(module), factory)(ctx)
tools = [t.policy() for t in agent["tools"]]
decide = agent.get("decide")
document = {
    "tools": tools,
    "decide": {
        "present": decide is not None,
        "callable": callable(decide),
        "async": inspect.iscoroutinefunction(decide)
        or inspect.iscoroutinefunction(getattr(type(decide), "__call__", None)),
    },
    "output": None,
}
if stated["output"] is not None:
    try:
        typed_output.resolve(stated["output"])
    except typed_output.OutputError as exc:
        document["output"] = str(exc)
pathlib.Path(out).write_text(json.dumps(document), encoding="utf-8")
"""


class ToolsError(ValueError):
    """The tool list could not be read from the code."""


def declared(agent: AgentDir) -> dict:
    """The manifest as a mapping; what else is wrong with it is `check`'s to say."""
    try:
        document = agent.manifest()
    except yaml.YAMLError:
        raise ToolsError("agent.yaml is not YAML") from None
    if not isinstance(document, dict):
        raise ToolsError("agent.yaml is not a mapping")
    return document


def code_tools(agent: AgentDir) -> list[dict[str, Any]]:
    """The tools `create_agent` returns, in its order, as the manifest lists them."""
    return read_code(agent)[0]


def _attempt(agent: AgentDir) -> tuple[dict | None, dict | None, ToolsError | None]:
    """The manifest, what the code gave, and why the code could not be read. A manifest
    that cannot be read leaves all three empty: `check` has said so already."""
    try:
        manifest = declared(agent)
    except ToolsError:
        return None, None, None
    try:
        return manifest, _document(agent), None
    except ToolsError as e:
        return manifest, None, e


def decide_problems(agent: AgentDir) -> list[str]:
    """Where the manifest and the code disagree about a model: `model: null` needs a plain
    function `decide` in what `create_agent` returns, and a model forbids one. Code that
    cannot be read has nothing to compare for an agent that declares a model, since nothing
    about a model depends on it (`render --check` says why); for `model: null` the
    declaration is exactly what the code must confirm, so that is reported."""
    return _decide_problems(agent, *_attempt(agent))


def code_problems(agent: AgentDir) -> list[str]:
    """Everything `check` asks of the code in one reading of it: `decide_problems`, and
    that the output type a schema 2 manifest names is a dataclass the SDK can hold a
    session to. An output is not judged when the code cannot be read; `render --check`
    says why it cannot."""
    manifest, document, error = _attempt(agent)
    problems = _decide_problems(agent, manifest, document, error)
    if document is not None and document.get("output") is not None:
        problems.append(f"{agent.name}: agent.yaml output: {document['output']}")
    return problems


def _decide_problems(
    agent: AgentDir, manifest: dict | None, document: dict | None, error: ToolsError | None
) -> list[str]:
    if manifest is None:
        return []
    model_free = "model" in manifest and manifest["model"] is None
    if document is None:
        if not model_free:
            return []
        return [
            (
                f"{agent.name}: agent.yaml declares model: null, but the code could not be "
                f"read ({error}), so the decide function it requires could not be confirmed"
            )
        ]
    decide = document["decide"]
    if model_free and not decide["present"]:
        return [
            (
                f"{agent.name}: agent.yaml declares model: null but create_agent returns no "
                'decide function; add `"decide": decide` to what it returns, or declare a '
                "model in agent.yaml and grant it under capabilities.models in deploy/agent.yaml"
            )
        ]
    if model_free and not decide["callable"]:
        return [
            (
                f"{agent.name}: the decide create_agent returns is not callable; it must be a "
                "plain function taking (task, results)"
            )
        ]
    if model_free and decide["async"]:
        return [
            (
                f"{agent.name}: the decide create_agent returns is an async function; it must "
                "be a plain `def decide(task, results)`, which the SDK calls and does not await"
            )
        ]
    if not model_free and "model" in manifest and decide["present"]:
        return [
            (
                f"{agent.name}: create_agent returns a decide function but agent.yaml declares "
                "a model; remove `decide` from what it returns, or set model: null in agent.yaml "
                "and capabilities.models: [] in deploy/agent.yaml"
            )
        ]
    return []


def read_code(agent: AgentDir) -> tuple[list[dict[str, Any]], dict[str, bool]]:
    """What `create_agent` returns: its tools as the manifest lists them, and what it
    returns for `decide`: whether it is present, callable and an async function."""
    document = _document(agent)
    return document["tools"], document["decide"]


def _stated(manifest: dict) -> dict[str, Any]:
    """What the factory's context and the output check take from the manifest."""
    current = structure.is_current(manifest)
    output = manifest.get("output")
    return {
        "name": str(manifest.get("name") or ""),
        "metadata": manifest.get("metadata") if current else None,
        "output": output if current and isinstance(output, str) else None,
    }


def _document(agent: AgentDir) -> dict[str, Any]:
    """One reading of the code: `tools`, `decide`, and `output`, which is why the output
    type the manifest names cannot be one, or None."""
    manifest = declared(agent)
    if not agent.src.is_dir():
        raise ToolsError("the agent has no src/ directory, so there is no code to read")
    with tempfile.TemporaryDirectory(prefix="zetra-agents-tools-") as tmp:
        root = Path(tmp)
        try:
            testing.lay_out(agent, root / "app")
        except (OSError, shutil.Error) as e:
            first = e.args[0][0] if isinstance(e, shutil.Error) and e.args[0] else None
            reason = first[2] if first else str(e) or type(e).__name__
            raise ToolsError(
                f"cannot copy src/ to read the code: {' '.join(reason.split())[:300]}"
            ) from None
        (root / "sandbox" / "workspace").mkdir(parents=True)
        out = root / "tools.json"
        environment = testing.child_environment(root / "app", root / "sandbox")
        try:
            done = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    READER,
                    str(manifest.get("entrypoint")),
                    str(manifest.get("instructions")),
                    str(out),
                    json.dumps(_stated(manifest)),
                ],
                env=environment,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ToolsError("create_agent did not return within 60 seconds") from None
        if done.returncode != 0 or not out.is_file():
            last = (done.stderr.strip().splitlines() or ["no output"])[-1]
            hint = (
                "; install the workspace first: `just setup`"
                if "ModuleNotFoundError" in last
                else ""
            )
            raise ToolsError(f"cannot read the tools from the code: {last[:300]}{hint}")
        document = json.loads(out.read_text(encoding="utf-8"))
    tools = document["tools"]
    names = [t["name"] for t in tools]
    if len(set(names)) != len(names):
        raise ToolsError("create_agent returns two tools with the same name")
    for tool in tools:
        if not TOOL_NAME.match(tool["name"]) or not EFFECT.match(tool["effect"]):
            raise ToolsError(f"tool {tool['name']!r} has a name or effect that cannot be listed")
        if "toolset" in tool and not TOOLSET.match(tool["toolset"]):
            raise ToolsError(f"tool {tool['name']!r} has a toolset that cannot be listed")
        if "timeout_seconds" in tool and type(tool["timeout_seconds"]) is not int:
            raise ToolsError(f"tool {tool['name']!r} has a timeout that cannot be listed")
    return document


def block(tools: list[dict[str, Any]]) -> str:
    """The `tools:` block: a name and an effect, and the rest of a policy where the code
    states one. A tool that states none is written as schema 1 always wrote it."""
    if not tools:
        return "tools: []\n"
    return "tools:\n" + "".join(_entry(t) for t in tools)


def _entry(tool: dict[str, Any]) -> str:
    lines = [f"  - name: {_scalar(tool['name'])}", f"    effect: {tool['effect']}"]
    if "toolset" in tool:
        lines.append(f"    toolset: {_scalar(tool['toolset'])}")
    if "timeout_seconds" in tool:
        lines.append(f"    timeout_seconds: {tool['timeout_seconds']}")
    return "".join(line + "\n" for line in lines)


def _scalar(name: str) -> str:
    """The name as YAML reads back as that text: `on`, `yes` and `null` need quotes."""
    try:
        plain = yaml.safe_load(name) == name
    except yaml.YAMLError:
        plain = False
    return name if plain else json.dumps(name)


def _mapping(tools: object) -> dict | None:
    """name -> policy (its effect, and its toolset and timeout where stated), or None when
    the list is not a list of mappings with distinct names. Any other key of an entry is
    not the code's to state and is left to `check`."""
    if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
        return None
    mapping = {t.get("name"): {k: t.get(k) for k in POLICY if k in t} for t in tools}
    return mapping if len(mapping) == len(tools) else None


def with_tools(text: str, tools: list[dict[str, Any]]) -> str:
    """`text` with its top-level `tools:` block replaced, comments inside the block
    included, and everything outside it kept (a missing final newline is added)."""
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += newline
    starts = [i for i, line in enumerate(lines) if TOOLS_KEY.match(line)]
    if len(starts) > 1:
        raise ToolsError("agent.yaml has more than one top-level tools: key")
    try:
        before = yaml.safe_load(text)
    except yaml.YAMLError:
        before = None
    if not starts and isinstance(before, dict) and "tools" in before:
        # A quoted or oddly spaced key: appending a block would leave two.
        raise ToolsError("agent.yaml: write `tools:` as a plain key at the left margin")
    if not starts:
        updated = "".join(lines) + block(tools).replace("\n", newline)
    else:
        start = end = starts[0]
        end += 1
        # The value: indented lines, a sequence written at the key's own indentation, and
        # blank lines between them (blank lines after the last entry stay where they are).
        while end < len(lines) and (lines[end][0] in " \t-" or not lines[end].strip()):
            end += 1
        while not lines[end - 1].strip():
            end -= 1
        updated = (
            "".join(lines[:start]) + block(tools).replace("\n", newline) + "".join(lines[end:])
        )
    try:
        rewritten = yaml.safe_load(updated)
    except yaml.YAMLError:
        rewritten = None
    if not isinstance(rewritten, dict) or _mapping(rewritten.get("tools")) != _mapping(tools):
        raise ToolsError("agent.yaml tools: could not be rewritten in place; edit it by hand")
    return updated


def describe(declared: dict | None, wanted: dict) -> str | None:
    """How a manifest's name -> policy mapping differs from the code's, or None."""
    if declared == wanted:
        return None
    if declared is None:
        return "tools: is not a list of distinct name and effect pairs"
    changes = [
        f"{name} ({wanted[name].get('effect')}) is in the code but not listed"
        for name in wanted.keys() - declared.keys()
    ]
    changes += [f"{name} is listed but not in the code" for name in declared.keys() - wanted.keys()]
    for name in wanted.keys() & declared.keys():
        code, listed = wanted[name], declared[name]
        if code.get("effect") != listed.get("effect"):
            changes.append(
                f"{name} is {code.get('effect')} in the code but listed {listed.get('effect')}"
            )
        for field, what in (("toolset", "toolset"), ("timeout_seconds", "timeout")):
            if code.get(field) != listed.get(field):
                changes.append(
                    f"{name} has the {what} {_said(code.get(field))} in the code but is listed "
                    f"with {_said(listed.get(field))}"
                )
    return "; ".join(sorted(changes))


def _said(value: object) -> str:
    return "none" if value is None else str(value)


def difference(agent: AgentDir) -> str | None:
    """What `render` would change in this agent's manifest, or None when it agrees."""
    return describe(_mapping(declared(agent).get("tools")), _mapping(code_tools(agent)))


def write(agent: AgentDir) -> bool:
    """Rewrite the manifest's tool list from the code; True when the file changed. A list
    that already agrees keeps its order and layout: the manifest's bytes are hashed into
    every release."""
    tools = code_tools(agent)
    if _mapping(declared(agent).get("tools")) == _mapping(tools):
        return False
    # Bytes, not text mode: universal newlines would rewrite a CRLF file's every line.
    text = agent.manifest_path.read_bytes().decode("utf-8")
    agent.manifest_path.write_bytes(with_tools(text, tools).encode("utf-8"))
    return True
