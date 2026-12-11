"""Where each part of an agent lives, and the check that holds an agent to it
(docs/agent-structure.md).

An agent written to spec schema 2 keeps its parts apart, each where a reader expects it:

    agents/<name>/
      agent.yaml                      the Agent Spec: governance block, tool policies, skills
      skills/<skill>/SKILL.md         the agent's own skills (shared ones are in /skills)
      src/<package>/factory.py        create_agent: puts the parts together, holds no logic
      src/<package>/dependencies.py   what the tools are built from (optional)
      src/<package>/types.py          the output type, when agent.yaml declares one
      src/<package>/instructions/     the role and its limits
      src/<package>/tools/            the tools, one module or package per toolset
      evaluation/suite.yaml           what a release is graded on

What the spec must state is the SDK's rule (`agent_runtime.spec`), read from there so the
image and this check cannot disagree; where the parts live is this module's.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from zetra_agents.layout import AgentDir

SCHEMA = 2  # `agent_runtime.spec.SCHEMA`; a test holds the two together
DOCUMENT = "docs/agent-structure.md"
FACTORY = "factory"
TYPES = "types"
TOOLS = "tools"
INSTRUCTIONS = "instructions"
# The sections a skill's SKILL.md should have (the playbook's skill contract).
SECTIONS = (
    "Use this skill when",
    "Do not use this skill when",
    "Procedure",
    "Safety constraints",
    "Completion criteria",
)
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+\Z")
REFERENCE = re.compile(r"^[A-Za-z0-9_.]+:[A-Za-z0-9_]+\Z")
POLICY_HINT = (
    "a tool's toolset and timeout are stated in the code, as `Tool(fn, effect, toolset, "
    "timeout_seconds)` or `toolset(...)`, and written to agent.yaml by `zetra-agents render`"
)


def is_current(manifest: Any) -> bool:
    """Whether the manifest is written to schema 2 (as `agent_runtime.spec.is_current`,
    which an agent at schema 1 is checked without)."""
    version = manifest.get("schema_version") if isinstance(manifest, dict) else None
    return type(version) is int and version == SCHEMA


def spec_problems(name: str, manifest: dict[str, Any]) -> list[str]:
    """What the SDK would refuse in this spec when it builds the agent."""
    try:
        from agent_runtime import spec
    except ImportError:
        return [
            (
                f"{name}: agent.yaml is at schema {SCHEMA} and the SDK that states its rules is "
                "not installed; install the workspace first: `just setup`"
            )
        ]
    found = spec.problems(manifest)
    problems = [f"{name}: agent.yaml {p}" for p in found]
    if any("states no toolset" in p or "states no timeout_seconds" in p for p in found):
        problems.append(f"{name}: {POLICY_HINT}")
    return problems


def layout_problems(agent: AgentDir, manifest: dict[str, Any]) -> list[str]:
    """Where a part of the agent is not where the structure puts it."""
    name = agent.name
    if not agent.src.is_dir():
        return [f"{name}: an agent at schema {SCHEMA} has its code under src/<package>/"]
    package = agent.package_dir()
    if package is None:
        return []  # `check` says that src/ must hold exactly one package
    pkg = package.name
    problems = []
    if manifest.get("entrypoint") != f"{pkg}.{FACTORY}:create_agent":
        problems.append(
            f"{name}: agent.yaml entrypoint must be {pkg}.{FACTORY}:create_agent; the factory "
            f"is src/{pkg}/{FACTORY}.py"
        )
    if not (package / f"{FACTORY}.py").is_file():
        problems.append(f"{name}: src/{pkg}/{FACTORY}.py is missing; it holds create_agent")
    if not (package / TOOLS / "__init__.py").is_file():
        problems.append(
            f"{name}: src/{pkg}/{TOOLS}/ is not a package; the agent's tools live there, one "
            "module or package per toolset"
        )
    instructions = manifest.get("instructions")
    under = f"{pkg}/{INSTRUCTIONS}/"
    if not isinstance(instructions, str) or not instructions.startswith(under):
        problems.append(f"{name}: agent.yaml instructions must be a file under {under}")
    elif ".." in instructions.split("/") or not (agent.src / instructions).is_file():
        problems.append(f"{name}: agent.yaml instructions names a file that is not in src/")
    output = manifest.get("output")
    if isinstance(output, str) and REFERENCE.match(output):  # the SDK refuses any other
        if not output.startswith(f"{pkg}.{TYPES}:"):
            problems.append(
                f"{name}: agent.yaml output must name a class of {pkg}.{TYPES}; the output "
                f"type is in src/{pkg}/{TYPES}.py"
            )
        elif not (package / f"{TYPES}.py").is_file():
            problems.append(f"{name}: src/{pkg}/{TYPES}.py is missing; agent.yaml names it")
    return problems


def problems(agent: AgentDir, manifest: dict[str, Any]) -> list[str]:
    """Every way a schema 2 agent is not the structure: its spec, then its layout."""
    return spec_problems(agent.name, manifest) + layout_problems(agent, manifest)


def missing_sections(body: str) -> list[str]:
    """The sections of `SECTIONS` that no heading of a SKILL.md body starts with."""
    headings = [
        line.lstrip("#").strip().lower() for line in body.splitlines() if line.startswith("#")
    ]
    return [s for s in SECTIONS if not any(h.startswith(s.lower()) for h in headings)]
