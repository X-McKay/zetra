"""What `check` holds for an agent that lists skills, and the lock `render` writes
(sections 4 and 6 of `platform/registry/contract/skills.md`).

A listed skill is the agent's own (`agents/<name>/skills/<skill>/`) or a shared one
(`skills/<skill>/`), never both. Skill files are read only through
`agent_runtime.skills.format`, the one reader; this module decides what is a problem and
how it is worded. The reader is in the SDK, which this package
does not depend on, so it is imported when a skill is first read: an agent that lists no
skill is checked and rendered without the SDK, which is how `zetra init` runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import skills_ref

from zetra_agents import declaration, structure

if TYPE_CHECKING:
    from zetra_agents.layout import AgentDir

EFFECT = "sandbox_execute"
MAX_SKILL_FILE = 32768  # bytes of SKILL.md (section 8.3)
SKILLS_DIR = "skills"
LOCK = "skills.lock"  # `fmt.LOCK`, stated here for the agent with no skills
COMMAND = "zetra-agents render"


class _Reader:
    """`agent_runtime.skills.format`, imported at first use."""

    def __getattr__(self, name: str) -> Any:
        from agent_runtime.skills import format as reader

        return getattr(reader, name)


fmt = _Reader()


def _names(manifest: Any) -> list[str]:
    """`fmt.listed`, which an agent with no `skills` key does not need the reader for."""
    if not isinstance(manifest, dict) or manifest.get("skills") is None:
        return []
    return fmt.listed(manifest)


def skills_dir(agent: AgentDir) -> Path:
    return agent.repo / SKILLS_DIR


def own_dir(agent: AgentDir) -> Path | None:
    """The agent's own skills directory, when it has one."""
    path = agent.root / SKILLS_DIR
    return path if path.is_dir() else None


def directory(agent: AgentDir, name: str) -> Path:
    """Where a listed skill is: the agent's own when it has one of that name, else the
    shared one. Raises `fmt.SkillError` for a name that is both."""
    return fmt.locate(name, skills_dir(agent), own_dir(agent))


def lock_path(agent: AgentDir) -> Path:
    return agent.root / LOCK


def listed(agent: AgentDir) -> list[str]:
    """The skills `agent.yaml` lists; [] for no key, an unreadable manifest or a bad list
    (`check` reports those)."""
    try:
        return _names(agent.manifest())
    except Exception:  # noqa: BLE001 - a manifest or list that cannot be read lists none
        return []


def read_all(agent: AgentDir, names: list[str]) -> list[fmt.Skill]:
    """Each listed skill as `format.read` reads it. Raises `fmt.SkillError`."""
    return [fmt.read(directory(agent, name)) for name in names]


def lock_text(agent: AgentDir) -> str | None:
    """What `skills.lock` should say, or None when the agent lists no skills."""
    names = listed(agent)
    return fmt.lock_text(read_all(agent, names)) if names else None


def write_lock(agent: AgentDir) -> bool:
    """Write the lock the listed skills give, or remove it when none are listed. True when
    a file changed. A skill that cannot be read leaves the lock alone; `check` says why."""
    path = lock_path(agent)
    try:
        text = lock_text(agent)
    except fmt.SkillError:
        return False
    if text is None:
        if path.is_file():
            path.unlink()
            return True
        return False
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def lock_differences(agent: AgentDir) -> list[str]:
    """Why the lock is not what `write_lock` would write; [] when it is."""
    names = listed(agent)
    if not names and not lock_path(agent).exists():
        return []
    found = fmt.lock_problems(names, skills_dir(agent), lock_path(agent), private=own_dir(agent))
    return [f"{p}; run `{COMMAND}`" for p in found]


def release_entries(agent: AgentDir) -> list[dict[str, Any]]:
    """The `spec.skills` of a release: one entry per listed skill, in name order."""
    skills = sorted(read_all(agent, listed(agent)), key=lambda s: s.name)
    return [fmt.release_entry(s) for s in skills]


def _requested_tools(manifest: dict[str, Any]) -> dict[str, set[str]]:
    block = manifest.get("requires")
    entries = block.get("tools") if isinstance(block, dict) else None
    found: dict[str, set[str]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("backend"), str):
            tools = entry.get("tools")
            found.setdefault(entry["backend"], set()).update(
                t for t in (tools if isinstance(tools, list) else []) if isinstance(t, str)
            )
    return found


def _requested_effects(agent: AgentDir, manifest: dict[str, Any]) -> set[str]:
    """The effects the agent asks for: `requires.effects` on the one-file layout, and
    `spec.capabilities.effects` of the hand-written Agent on the other."""
    if declaration.is_one_file(manifest):
        block = manifest.get("requires")
        value = block.get("effects") if isinstance(block, dict) else None
    else:
        try:
            spec = (agent.agent_cr() or {}).get("spec") or {}
            value = (spec.get("capabilities") or {}).get("effects")
        except Exception:  # noqa: BLE001 - an unreadable Agent is reported where it is read
            value = None
    return {e for e in value if isinstance(e, str)} if isinstance(value, list) else set()


def requested_effects(agent: AgentDir) -> list[str]:
    """The effects the agent requests, sorted: what the pod's `AGENT_EFFECTS` would say."""
    try:
        return sorted(_requested_effects(agent, agent.manifest()))
    except Exception:  # noqa: BLE001 - an unreadable manifest requests nothing; `check` reports it
        return []


def _lines(need: fmt.ToolNeed) -> list[str]:
    return [
        "    - backend: " + need.backend,
        "      tools: [" + ", ".join(need.tools) + "]",
    ]


def _tool_problems(name: str, skill: fmt.Skill, have: dict[str, set[str]]) -> list[str]:
    missing = [
        need
        for need in (skill.sidecar.tools if skill.sidecar else ())
        if not set(need.tools) <= have.get(need.backend, set())
    ]
    if not missing:
        return []
    lines = ["  requires:", "    tools:"]
    for need in missing:
        lines += _lines(need)
    head = f"{name}: skill {skill.name} needs tools the agent does not request; add to agent.yaml:"
    return ["\n".join([head, *lines])]


def _unlisted(agent: AgentDir, names: list[str]) -> list[str]:
    """A skill directory of the agent's own that `agent.yaml` does not list: it would be
    reviewed as the agent's and never reach its image."""
    own = own_dir(agent)
    return [
        f"{agent.name}: agents/{agent.name}/{SKILLS_DIR}/{entry.name} is a skill the agent "
        "does not list; add it under skills in agent.yaml or remove the directory"
        for entry in (sorted(own.iterdir()) if own is not None else [])
        if entry.is_dir() and entry.name != "__pycache__" and entry.name not in names
    ]


def _governance_problems(directory: Path) -> list[str]:
    """What the skill of a schema 2 agent states about itself: its owner and its version."""
    meta, _ = fmt.front_matter(directory)
    block = meta.get("metadata")
    block = block if isinstance(block, dict) else {}
    found = []
    owner = block.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        found.append(f"{fmt.SKILL_FILE} states no metadata.owner")
    version = block.get("version")
    if not isinstance(version, str) or not structure.SEMVER.match(version):
        found.append(f"{fmt.SKILL_FILE} states no metadata.version as a semantic version (1.2.3)")
    return found


def problems(agent: AgentDir, manifest: dict[str, Any]) -> list[str]:
    """The six rules of section 6, for an agent that lists skills; the agent with none has
    nothing to answer for here but a lock it should not have, an effect it should not
    request, and a skill directory of its own that it does not list."""
    name = agent.name
    try:
        names = _names(manifest)
    except fmt.SkillError as exc:
        return [f"{name}: {exc}"]
    requested = EFFECT in _requested_effects(agent, manifest)
    if names and not declaration.is_one_file(manifest):
        return [f"{name}: agent.yaml lists skills and has no requires block (one-file layout)"]
    found: list[str] = []
    if names:
        found += [
            f"{name}: src/ holds {entry.name}, where the image keeps skills; rename it"
            for entry in sorted(agent.src.iterdir() if agent.src.is_dir() else [])
            if entry.name in (SKILLS_DIR, LOCK)
        ]
    found += _unlisted(agent, names)
    skills: list[fmt.Skill] = []
    for skill_name in names:
        try:
            where = directory(agent, skill_name)
        except fmt.SkillError as exc:
            found.append(f"{name}: {exc}")
            continue
        if not where.is_dir():
            found.append(
                f"{name}: skill {skill_name} is not a directory under {SKILLS_DIR}/ or "
                f"agents/{name}/{SKILLS_DIR}/"
            )
            continue
        refused = [f"{name}: skill {skill_name}: {m}" for m in skills_ref.validate(where)]
        try:
            skill = fmt.read(where)
            size = (where / fmt.SKILL_FILE).stat().st_size
            if structure.is_current(manifest):
                refused += [f"{name}: skill {skill_name}: {p}" for p in _governance_problems(where)]
        except (fmt.SkillError, OSError) as exc:
            refused.append(f"{name}: skill {skill_name}: {exc}")
        else:
            if size > MAX_SKILL_FILE:
                refused.append(
                    f"{name}: skill {skill_name}: {fmt.SKILL_FILE} is {size} bytes, over "
                    f"{MAX_SKILL_FILE}"
                )
            skills.append(skill)
        found += refused
    if found:
        return found
    found += [f"{name}: {p}" for p in lock_differences(agent)]
    have = _requested_tools(manifest)
    for skill in skills:
        found += _tool_problems(name, skill, have)
    scripted = [s.name for s in skills if s.sidecar and s.sidecar.scripts]
    if scripted and not requested:
        found.append(
            f"{name}: skill {', '.join(scripted)} declares scripts, which run only with the "
            f"effect {EFFECT}; add to agent.yaml:\n  requires:\n    effects: [{EFFECT}]"
        )
    elif requested and not scripted:
        found.append(
            f"{name}: the agent requests {EFFECT} and no listed skill declares scripts; "
            "remove it from requires.effects"
        )
    return found


def notes(agent: AgentDir, manifest: dict[str, Any]) -> list[str]:
    """What `check` prints without failing: skills with no sidecar, `allowed-tools`
    fronts, which are ignored, and for a schema 2 agent the sections its skills lack."""
    found = []
    try:
        names = _names(manifest)
    except fmt.SkillError:
        return []
    for skill_name in names:
        try:
            where = directory(agent, skill_name)
            skill = fmt.read(where)
            meta, body = fmt.front_matter(where)
        except fmt.SkillError:
            continue
        if skill.sidecar is None:
            found.append(
                f"{agent.name}: skill {skill_name} has no {fmt.SIDECAR}: its tool needs are "
                "unknown and its scripts do not run"
            )
        if "allowed-tools" in meta:
            found.append(
                f"{agent.name}: skill {skill_name} has allowed-tools in {fmt.SKILL_FILE}; "
                "it is ignored"
            )
        missing = structure.missing_sections(body) if structure.is_current(manifest) else []
        if missing:
            found.append(
                f"{agent.name}: skill {skill_name} has no section headed: {'; '.join(missing)} "
                f"({structure.DOCUMENT})"
            )
    return found
