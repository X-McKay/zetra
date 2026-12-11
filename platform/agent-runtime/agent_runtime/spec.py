"""The Agent Spec an image carries: what `agent.yaml` must state at schema 2, and the check
that holds an agent to it before any of its code runs (docs/agent-structure.md).

Schema 1 is the manifest as it was: an entrypoint, instructions, a model and a list of tool
names and effects. Schema 2 adds the governance block, a policy for every tool and an
optional typed output, and refuses a key nothing reads. `problems` is the one statement of
those rules: the runtime calls it when it builds the agent, so a session of an agent whose
spec is incomplete ends as an agent error, and `zetra-agents check` calls it so the author
hears first.

The owner and the budget are not here. They are fields of the Agent resource, which the
platform's admission requires, and the image never sees them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from agent_runtime import tools as tool_rules

SCHEMA = 2
CONTRACT_VERSION = 1
# Lowest first. `human_governed` is in the playbook's vocabulary and is refused here: no
# part of this platform holds an action until a person approves it, and a spec may not
# claim a control that does not exist.
EXECUTION_CLASSES = ("ephemeral", "durable")
NOT_OFFERED = ("human_governed",)
GOVERNANCE_TIERS = ("low", "medium", "high", "critical")
DATA_CLASSIFICATIONS = ("public", "internal", "confidential", "restricted")
# The least execution class an agent with a tool of each effect may declare. Reading needs
# none; writing the workspace is a reversible write, kept by the session's snapshots, and a
# skill's script writes there too.
MINIMUM_CLASS = {
    "workspace_read": "ephemeral",
    "remote_read": "ephemeral",
    "workspace_write": "durable",
    "sandbox_execute": "durable",
}
TOP_KEYS = (
    "schema_version",
    "name",
    "entrypoint",
    "instructions",
    "model",
    "tools",
    "skills",
    "metadata",
    "output",
    "requires",
)
METADATA_KEYS = ("contract_version", "execution_class", "governance_tier", "data_classification")
TOOL_KEYS = ("name", *tool_rules.POLICY_FIELDS)
OUTPUT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*\Z")


class SpecError(ValueError):
    """`agent.yaml` is not a complete Agent Spec. The message names fields, never values
    an author did not write as one of a fixed vocabulary."""


@dataclass(frozen=True)
class Metadata:
    """The governance block of a schema 2 spec, as the factory's context carries it."""

    contract_version: int
    execution_class: str
    governance_tier: str
    data_classification: str


def is_current(manifest: Any) -> bool:
    """Whether the manifest is written to schema 2. Anything else is read as schema 1."""
    version = manifest.get("schema_version") if isinstance(manifest, dict) else None
    return type(version) is int and version == SCHEMA


def _one_of(value: Any, allowed: tuple[str, ...]) -> bool:
    return isinstance(value, str) and value in allowed


def _metadata_problems(block: Any) -> list[str]:
    if not isinstance(block, dict):
        return [
            (
                "metadata is missing: schema 2 states contract_version, execution_class, "
                "governance_tier and data_classification"
            )
        ]
    found = [
        f"metadata.{key} is not a field of the spec"
        for key in sorted(k for k in block if isinstance(k, str) and k not in METADATA_KEYS)
    ]
    if any(not isinstance(k, str) for k in block):
        found.append("metadata has a key that is not text")
    version = block.get("contract_version")
    if type(version) is not int or version != CONTRACT_VERSION:
        found.append(f"metadata.contract_version must be {CONTRACT_VERSION}")
    execution = block.get("execution_class")
    if _one_of(execution, NOT_OFFERED):
        found.append(
            f"metadata.execution_class {execution} is not offered: nothing on this platform "
            "holds an action for a person's approval"
        )
    elif not _one_of(execution, EXECUTION_CLASSES):
        found.append(f"metadata.execution_class must be one of {', '.join(EXECUTION_CLASSES)}")
    if not _one_of(block.get("governance_tier"), GOVERNANCE_TIERS):
        found.append(f"metadata.governance_tier must be one of {', '.join(GOVERNANCE_TIERS)}")
    if not _one_of(block.get("data_classification"), DATA_CLASSIFICATIONS):
        found.append(
            f"metadata.data_classification must be one of {', '.join(DATA_CLASSIFICATIONS)}"
        )
    return found


def _tool_problems(entries: Any) -> list[str]:
    if not isinstance(entries, list):
        return ["tools must be a list"]
    found = []
    for index, entry in enumerate(entries):
        where = f"tools[{index}]"
        if not isinstance(entry, dict):
            found.append(f"{where} must be a mapping")
            continue
        found += [
            f"{where}.{key} is not a field of a tool"
            for key in sorted(k for k in entry if isinstance(k, str) and k not in TOOL_KEYS)
        ]
        if not tool_rules.is_toolset(entry.get("toolset")):
            found.append(f"{where} states no toolset (lowercase letters, digits and underscores)")
        if not tool_rules.is_timeout(entry.get("timeout_seconds")):
            found.append(
                f"{where} states no timeout_seconds (a whole number from 1 to "
                f"{tool_rules.MAX_TIMEOUT_SECONDS})"
            )
    return found


def effects(manifest: dict) -> set[str]:
    """Every effect the spec gives the agent: its tools', and the ones it requests for the
    runtime's own tools."""
    found = {
        entry["effect"]
        for entry in manifest.get("tools") or []
        if isinstance(entry, dict) and isinstance(entry.get("effect"), str)
    }
    requires = manifest.get("requires")
    requested = requires.get("effects") if isinstance(requires, dict) else None
    if isinstance(requested, list):
        found |= {e for e in requested if isinstance(e, str)}
    return found


def minimum_class(found: set[str]) -> str:
    """The least execution class an agent with these effects may declare."""
    ranks = [EXECUTION_CLASSES.index(MINIMUM_CLASS[e]) for e in found if e in MINIMUM_CLASS]
    return EXECUTION_CLASSES[max(ranks, default=0)]


def _class_problems(manifest: dict) -> list[str]:
    block = manifest.get("metadata")
    declared = block.get("execution_class") if isinstance(block, dict) else None
    if not _one_of(declared, EXECUTION_CLASSES):
        return []
    needed = minimum_class(effects(manifest))
    if EXECUTION_CLASSES.index(declared) >= EXECUTION_CLASSES.index(needed):
        return []
    writers = sorted(e for e in effects(manifest) if MINIMUM_CLASS.get(e) == needed)
    return [
        (
            f"metadata.execution_class is {declared} and the agent has the effect "
            f"{', '.join(writers)}, which needs at least {needed}"
        )
    ]


def problems(manifest: Any) -> list[str]:
    """Why a schema 2 manifest is not a complete Agent Spec; [] when it is, and for a
    manifest written to schema 1, which makes none of these statements."""
    if not is_current(manifest):
        return []
    found = [
        f"{key} is not a field of the spec"
        for key in sorted(k for k in manifest if isinstance(k, str) and k not in TOP_KEYS)
    ]
    found += _metadata_problems(manifest.get("metadata"))
    found += _tool_problems(manifest.get("tools"))
    found += _class_problems(manifest)
    if "output" in manifest and (
        not isinstance(manifest["output"], str) or not OUTPUT.match(manifest["output"])
    ):
        found.append("output must name a class as module:Class")
    return found


def validate(manifest: Any) -> None:
    """Raise SpecError with the first problems of a schema 2 manifest."""
    found = problems(manifest)
    if found:
        more = f" (and {len(found) - 2} more)" if len(found) > 2 else ""
        raise SpecError("; ".join(found[:2]) + more)


def metadata(manifest: Any) -> Metadata | None:
    """The governance block of a valid schema 2 manifest; None at schema 1."""
    if not is_current(manifest):
        return None
    validate(manifest)
    block = manifest["metadata"]
    return Metadata(**{key: block[key] for key in METADATA_KEYS})
