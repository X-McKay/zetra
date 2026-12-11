"""Tool registration with effect classes (spec 11.7), each tool's policy, and the decisions a
model-free agent makes."""

import inspect
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

# The effects an agent author's tool may have. remote_write is not admitted.
AUTHOR_EFFECTS = {"workspace_read", "workspace_write", "remote_read"}
# The whole vocabulary. `sandbox_execute` belongs to the built-in skill launcher and to no
# tool an author writes (platform/registry/contract/skills.md, section 7.1).
EFFECTS = AUTHOR_EFFECTS | {"sandbox_execute"}
# Tools the runtime provides for skills. An author's tool may not take one of these names.
RESERVED_NAMES = ("skill_use", "skill_file", "skill_run")
# A toolset groups the tools of one domain under one policy (docs/agent-structure.md).
TOOLSET = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
# One tool call must end inside its boundary, which the Session Runner gives 290 seconds.
MAX_TIMEOUT_SECONDS = 270
# The policy fields of a tool beside its name, in the order the manifest lists them.
POLICY_FIELDS = ("effect", "toolset", "timeout_seconds")


@dataclass(frozen=True)
class Tool:
    """One tool: the async function the model calls and the policy it runs under.

    `effect` says what the tool may touch. `toolset` and `timeout_seconds` are its policy
    under spec schema 2, where every tool states both and `agent.yaml` lists the same
    values: the call is cancelled after `timeout_seconds` and the model is told it timed
    out. With no timeout the call runs for as long as its boundary does, as it always has.
    """

    fn: Callable[..., Awaitable[dict]]
    effect: str
    toolset: str | None = None
    timeout_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.effect not in EFFECTS:
            raise ValueError(f"effect {self.effect} is not admitted")
        if not inspect.iscoroutinefunction(self.fn) or not self.fn.__doc__:
            raise ValueError("tools must be async callables with a docstring (the description)")
        if self.toolset is not None and not is_toolset(self.toolset):
            raise ValueError("a toolset name is lowercase letters, digits and underscores")
        if self.timeout_seconds is not None and not is_timeout(self.timeout_seconds):
            raise ValueError(
                f"timeout_seconds must be a whole number from 1 to {MAX_TIMEOUT_SECONDS}"
            )

    def policy(self) -> dict[str, Any]:
        """The tool as `agent.yaml` lists it: its name, its effect, and the policy fields
        it states."""
        stated = {"name": self.fn.__name__, "effect": self.effect}
        if self.toolset is not None:
            stated["toolset"] = self.toolset
        if self.timeout_seconds is not None:
            stated["timeout_seconds"] = self.timeout_seconds
        return stated


def is_toolset(value: Any) -> bool:
    return isinstance(value, str) and TOOLSET.match(value) is not None


def is_timeout(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_TIMEOUT_SECONDS


def toolset(
    name: str,
    effect: str,
    functions: Iterable[Callable[..., Awaitable[dict]]],
    *,
    timeout_seconds: int,
) -> list[Tool]:
    """The tools of one toolset, which share an effect and a timeout:

    return toolset("monitoring", "remote_read", [inspect_instance, ...], timeout_seconds=30)
    """
    return [Tool(fn, effect, name, timeout_seconds) for fn in functions]


@dataclass(frozen=True)
class ToolCall:
    """`decide` returns this to have the next boundary run the tool `name` with `arguments`."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Done:
    """`decide` returns this to complete the session; `summary` is its short result."""

    summary: str


@dataclass(frozen=True)
class ToolResult:
    """One tool call already made, as `decide` sees it: what was called and what came back,
    exactly as bounded for the session state (a tool's exception is `{"error": <type>}`)."""

    name: str
    arguments: dict[str, Any]
    result: Any
