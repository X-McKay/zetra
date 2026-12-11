"""The structure of an agent at spec schema 2 (docs/agent-structure.md): where each part
lives, what `check` refuses, and that the tooling and the SDK state the same rules.

The rules of the spec itself are the SDK's and are tested there; the corpus in
`examples/declarations/` holds one refused example for each. These tests hold the parts the
corpus cannot: the two statements of each constant, the skills an agent keeps beside its
source, and what `render` writes for a tool's policy.
"""

import shutil
from pathlib import Path

import pytest
import yaml
from agent_runtime import spec
from agent_runtime import tools as sdk_tools

from zetra_agents import cli, layout, manifest, render, skills, structure

EXAMPLE = Path(__file__).parents[1] / "examples" / "declarations" / "valid" / "structured-agent"
NAME = "structured-agent"
PACKAGE = "structured_agent"
SKILL = "summarise-notes"
REV = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(EXAMPLE, root)
    (root / "pyproject.toml").write_text('[project]\nname = "corpus"\nversion = "0"\n')
    (root / "uv.lock").write_text("version = 1\n")
    return root


def agent_of(repo):
    return layout.AgentDir(repo / "agents" / NAME)


def edit_manifest(repo, change):
    path = agent_of(repo).manifest_path
    document = yaml.safe_load(path.read_text())
    change(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False))


def check(repo, capsys):
    capsys.readouterr()
    code = cli.main(["--repo", str(repo), "check"])
    captured = capsys.readouterr()
    return code, captured.err.splitlines(), captured.out


def test_the_tooling_and_the_sdk_state_the_same_rules():
    assert structure.SCHEMA == spec.SCHEMA
    assert manifest.TOOLSET.pattern == sdk_tools.TOOLSET.pattern
    assert manifest.POLICY == sdk_tools.POLICY_FIELDS
    for document in ({"schema_version": 2}, {"schema_version": 1}, {"schema_version": "2"}, {}, 2):
        assert structure.is_current(document) == spec.is_current(document)


def test_the_agents_left_at_schema_1_are_the_ones_that_existed_and_no_others():
    # Adding a name here is a decision about the platform, not a way past `check`.
    assert layout.SCHEMA_ONE == layout.FIXTURES | {
        "conformance",
        "conformance-b",
        "alias-rehearsal-fail",
        "alias-rehearsal-pass",
        "skill-rehearsal",
    }
    assert not {"db-admin", "investigator"} & layout.SCHEMA_ONE


def test_an_agent_with_every_part_passes_and_has_nothing_noted(repo, capsys):
    code, problems, out = check(repo, capsys)
    assert (code, problems) == (0, [])
    assert "has no section headed" not in out and "has no zetra.yaml" not in out
    assert manifest.difference(agent_of(repo)) is None


def test_a_schema_1_agent_with_code_is_refused(repo, capsys):
    def to_schema_one(document):
        document["schema_version"] = 1
        del document["metadata"], document["output"]

    edit_manifest(repo, to_schema_one)
    code, problems, _ = check(repo, capsys)
    assert code == 1
    assert problems == [
        (
            f"{NAME}: agent.yaml is not written to spec schema 2 (schema_version: 2), which every "
            "agent with code is held to; see docs/agent-structure.md"
        )
    ]


def remove(path):
    def change(agent):
        (agent.root / path).unlink()

    return change


def move_instructions(agent):
    source = agent.package_dir() / "instructions" / "base.md"
    source.rename(agent.package_dir() / "base.md")
    edit_manifest(agent.repo, lambda d: d.update(instructions=f"{PACKAGE}/base.md"))


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (remove(f"src/{PACKAGE}/factory.py"), f"src/{PACKAGE}/factory.py is missing"),
        (remove(f"src/{PACKAGE}/tools/__init__.py"), f"src/{PACKAGE}/tools/ is not a package"),
        (remove(f"src/{PACKAGE}/types.py"), f"src/{PACKAGE}/types.py is missing"),
        (
            remove(f"src/{PACKAGE}/instructions/base.md"),
            "instructions names a file that is not in src/",
        ),
        (move_instructions, f"instructions must be a file under {PACKAGE}/instructions/"),
        (
            lambda a: edit_manifest(
                a.repo, lambda d: d.update(instructions=f"{PACKAGE}/instructions/../types.py")
            ),
            "instructions names a file that is not in src/",
        ),
        (
            lambda a: edit_manifest(
                a.repo, lambda d: d.update(entrypoint=f"{PACKAGE}.tools.notes:tools")
            ),
            f"entrypoint must be {PACKAGE}.factory:create_agent",
        ),
        (
            lambda a: edit_manifest(
                a.repo, lambda d: d.update(output=f"{PACKAGE}.factory:Summary")
            ),
            f"output must name a class of {PACKAGE}.types",
        ),
    ],
)
def test_a_part_that_is_not_where_the_structure_puts_it_is_named(repo, change, says):
    agent = agent_of(repo)
    change(agent)
    found = structure.layout_problems(agent, agent.manifest())
    assert len(found) == 1 and says in found[0], found
    assert found[0].startswith(f"{NAME}: ")


def test_an_output_that_is_not_a_reference_is_the_specs_problem_alone(repo):
    edit_manifest(repo, lambda d: d.update(output="Summary"))
    agent = agent_of(repo)
    assert structure.layout_problems(agent, agent.manifest()) == []
    assert structure.spec_problems(NAME, agent.manifest()) == [
        f"{NAME}: agent.yaml output must name a class as module:Class"
    ]


def test_an_output_type_the_session_cannot_be_held_to_is_refused(repo, capsys):
    types = agent_of(repo).package_dir() / "types.py"
    types.write_text(types.read_text().replace("points: tuple[str, ...]", "points: set[str]"))
    code, problems, _ = check(repo, capsys)
    assert code == 1
    assert problems == [
        f"{NAME}: agent.yaml output: output.points has a type an output cannot hold (set[str])"
    ]


def test_a_tool_without_a_policy_is_told_where_the_policy_is_stated():
    document = {
        "schema_version": 2,
        "metadata": {
            "contract_version": 1,
            "execution_class": "ephemeral",
            "governance_tier": "low",
            "data_classification": "internal",
        },
        "tools": [{"name": "look", "effect": "remote_read"}],
    }
    found = structure.spec_problems("demo", document)
    assert found == [
        "demo: agent.yaml tools[0] states no toolset (lowercase letters, digits and underscores)",
        "demo: agent.yaml tools[0] states no timeout_seconds (a whole number from 1 to 270)",
        f"demo: {structure.POLICY_HINT}",
    ]


# The agent's own skills.


def test_a_skill_of_the_agent_is_found_beside_its_source_and_pinned(repo):
    agent = agent_of(repo)
    assert skills.own_dir(agent) == agent.root / "skills"
    assert skills.directory(agent, SKILL) == agent.root / "skills" / SKILL
    assert not skills.skills_dir(agent).exists()  # the repository has no shared skill
    assert skills.lock_differences(agent) == []
    (entry,) = skills.release_entries(agent)
    assert entry["name"] == SKILL and entry["version"] == "1.0.0"


def test_a_skill_that_is_both_the_agents_and_shared_is_refused(repo, capsys):
    agent = agent_of(repo)
    shutil.copytree(agent.root / "skills" / SKILL, repo / "skills" / SKILL)
    code, problems, _ = check(repo, capsys)
    assert code == 1 and len(problems) == 1
    assert SKILL in problems[0] and "both" in problems[0]


def test_a_shared_skill_is_used_when_the_agent_has_none_of_that_name(repo, capsys):
    agent = agent_of(repo)
    (repo / "skills").mkdir()
    shutil.move(agent.root / "skills" / SKILL, repo / "skills" / SKILL)
    (agent.root / "skills").rmdir()
    assert skills.directory(agent, SKILL) == repo / "skills" / SKILL
    assert check(repo, capsys)[:2] == (0, [])  # the same bytes, so the same lock


def test_a_skill_directory_the_agent_does_not_list_is_refused(repo, capsys):
    agent = agent_of(repo)
    shutil.copytree(agent.root / "skills" / SKILL, agent.root / "skills" / "left-behind")
    code, problems, _ = check(repo, capsys)
    assert code == 1
    assert problems == [
        (
            f"{NAME}: agents/{NAME}/skills/left-behind is a skill the agent does not list; add it "
            "under skills in agent.yaml or remove the directory"
        )
    ]


@pytest.mark.parametrize(
    ("old", "new", "says"),
    [
        ("  owner: dev@example.com\n", "", "SKILL.md states no metadata.owner"),
        ("  version: 1.0.0\n", "  version: '1.0'\n", "states no metadata.version as a semantic"),
        ("  version: 1.0.0\n", "", "states no metadata.version as a semantic"),
    ],
)
def test_a_skill_of_a_schema_2_agent_states_its_owner_and_version(repo, capsys, old, new, says):
    path = agent_of(repo).root / "skills" / SKILL / "SKILL.md"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    code, problems, _ = check(repo, capsys)
    assert code == 1 and len(problems) == 1
    assert problems[0].startswith(f"{NAME}: skill {SKILL}: ") and says in problems[0]


def test_a_missing_section_of_a_skill_is_noted_and_does_not_fail(repo, capsys):
    agent = agent_of(repo)
    path = agent.root / "skills" / SKILL / "SKILL.md"
    path.write_text(path.read_text().replace("## Safety constraints", "## Limits"))
    assert skills.write_lock(agent)  # the skill changed, so its digest did
    code, problems, out = check(repo, capsys)
    assert (code, problems) == (0, [])
    assert (
        f"{NAME}: skill {SKILL} has no section headed: Safety constraints "
        "(docs/agent-structure.md)" in out
    )


def test_the_sections_of_a_skill_are_found_by_their_headings():
    body = "\n".join(f"## {section}\n\ntext\n" for section in structure.SECTIONS)
    assert structure.missing_sections(body) == []
    assert structure.missing_sections(body.replace("## Procedure", "Procedure")) == ["Procedure"]
    assert structure.missing_sections(body.upper()) == []
    assert structure.missing_sections("") == list(structure.SECTIONS)


# What `render` writes for a tool's policy.

LOOK = {"name": "look", "effect": "remote_read", "toolset": "cluster", "timeout_seconds": 30}
NOTE = {"name": "note", "effect": "workspace_write"}


def test_the_tools_block_carries_the_policy_the_code_states():
    assert manifest.block([LOOK, NOTE]) == (
        "tools:\n"
        "  - name: look\n"
        "    effect: remote_read\n"
        "    toolset: cluster\n"
        "    timeout_seconds: 30\n"
        "  - name: note\n"
        "    effect: workspace_write\n"
    )
    assert yaml.safe_load(manifest.block([LOOK, NOTE]))["tools"] == [LOOK, NOTE]


def policies(*tools):
    return {tool["name"]: {k: v for k, v in tool.items() if k != "name"} for tool in tools}


def test_a_policy_that_differs_from_the_code_is_described():
    code = policies(LOOK)
    assert manifest.describe(policies(LOOK), code) is None
    assert manifest.describe(policies({**LOOK, "timeout_seconds": 5}), code) == (
        "look has the timeout 30 in the code but is listed with 5"
    )
    assert manifest.describe(policies({"name": "look", "effect": "remote_read"}), code) == (
        "look has the timeout 30 in the code but is listed with none; "
        "look has the toolset cluster in the code but is listed with none"
    )


def test_render_writes_a_changed_policy_and_check_refuses_a_stale_one(repo, capsys):
    agent = agent_of(repo)
    notes = agent.package_dir() / "tools" / "notes.py"
    notes.write_text(notes.read_text().replace("timeout_seconds=5", "timeout_seconds=7"))
    assert manifest.difference(agent) == (
        "read_notes has the timeout 7 in the code but is listed with 5"
    )
    assert manifest.write(agent)
    assert agent.manifest()["tools"][0] == {
        "name": "read_notes",
        "effect": "workspace_read",
        "toolset": "notes",
        "timeout_seconds": 7,
    }
    assert check(repo, capsys)[:2] == (0, [])


def test_rename_follows_the_output_type(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(render, "bootstrap", lambda *a, **k: {"lock": "skipped", "git": "skipped"})
    target = tmp_path / "repo"
    argv = ["init", str(target), "--name", "watcher", "--owner", "dev@example.com"]
    assert cli.main([*argv, "--zetra-rev", REV, "--no-lock", "--no-git"]) == 0
    agent = layout.find(target, "watcher")
    (agent.package_dir() / "types.py").write_text(
        "from dataclasses import dataclass\n\n\n@dataclass\nclass Report:\n    text: str\n"
    )
    text = agent.manifest_path.read_text()
    agent.manifest_path.write_text(
        text.replace("metadata:\n", "output: watcher.types:Report\nmetadata:\n")
    )
    assert structure.problems(agent, agent.manifest()) == []
    assert cli.main(["--repo", str(target), "rename", "watcher", "db-watch"]) == 0
    renamed = layout.find(target, "db-watch")
    assert renamed.manifest()["output"] == "db_watch.types:Report"
    assert structure.problems(renamed, renamed.manifest()) == []
