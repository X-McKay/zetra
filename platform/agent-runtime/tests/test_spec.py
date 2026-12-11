"""The Agent Spec at schema 2: what `agent.yaml` must state, and a tool's policy."""

import copy

import pytest

from agent_runtime import spec
from agent_runtime.tools import MAX_TIMEOUT_SECONDS, Tool, toolset


def manifest(**changes) -> dict:
    base = {
        "schema_version": 2,
        "name": "demo",
        "entrypoint": "demo.factory:create_agent",
        "instructions": "demo/instructions/base.md",
        "model": None,
        "metadata": {
            "contract_version": 1,
            "execution_class": "durable",
            "governance_tier": "low",
            "data_classification": "internal",
        },
        "tools": [
            {
                "name": "look",
                "effect": "remote_read",
                "toolset": "monitoring",
                "timeout_seconds": 30,
            },
            {
                "name": "note",
                "effect": "workspace_write",
                "toolset": "report",
                "timeout_seconds": 5,
            },
        ],
    }
    base.update(changes)
    return copy.deepcopy(base)


def with_metadata(**changes) -> dict:
    document = manifest()
    document["metadata"].update(changes)
    return document


def test_a_complete_spec_has_no_problems_and_gives_its_metadata():
    document = manifest(output="demo.types:Advisory", skills=["health-check"], requires={})
    assert spec.problems(document) == []
    spec.validate(document)
    assert spec.metadata(document) == spec.Metadata(1, "durable", "low", "internal")


@pytest.mark.parametrize("version", [1, None, "2", 2.0, True, 3])
def test_any_other_schema_version_is_read_as_schema_1_and_states_nothing(version):
    document = {"schema_version": version, "anything": 1, "tools": [{"name": "x"}]}
    assert spec.problems(document) == []
    assert spec.metadata(document) is None
    assert not spec.is_current(document)


def test_a_manifest_without_the_governance_block_is_refused():
    document = manifest()
    del document["metadata"]
    assert spec.problems(document) == [
        (
            "metadata is missing: schema 2 states contract_version, execution_class, "
            "governance_tier and data_classification"
        )
    ]
    with pytest.raises(spec.SpecError, match="metadata is missing"):
        spec.metadata(document)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"contract_version": 2}, "metadata.contract_version must be 1"),
        ({"contract_version": True}, "metadata.contract_version must be 1"),
        ({"execution_class": "eternal"}, "execution_class must be one of ephemeral, durable"),
        ({"execution_class": None}, "execution_class must be one of ephemeral, durable"),
        ({"governance_tier": "none"}, "governance_tier must be one of low, medium, high, critical"),
        ({"data_classification": "secret"}, "data_classification must be one of public"),
        ({"owner": "someone"}, "metadata.owner is not a field of the spec"),
    ],
)
def test_each_governance_field_is_held_to_its_vocabulary(change, says):
    assert any(says in problem for problem in spec.problems(with_metadata(**change)))


def test_a_field_missing_from_the_governance_block_is_named():
    document = manifest()
    del document["metadata"]["governance_tier"]
    assert spec.problems(document) == [
        "metadata.governance_tier must be one of low, medium, high, critical"
    ]


def test_human_governed_is_refused_because_nothing_holds_an_action_for_approval():
    found = spec.problems(with_metadata(execution_class="human_governed"))
    assert len(found) == 1 and "is not offered" in found[0]


def test_an_agent_that_writes_may_not_call_itself_ephemeral():
    found = spec.problems(with_metadata(execution_class="ephemeral"))
    assert found == [
        (
            "metadata.execution_class is ephemeral and the agent has the effect workspace_write, "
            "which needs at least durable"
        )
    ]


def test_an_agent_that_only_reads_may_be_ephemeral():
    document = with_metadata(execution_class="ephemeral")
    document["tools"] = document["tools"][:1]
    assert spec.problems(document) == []
    assert spec.minimum_class(spec.effects(document)) == "ephemeral"


def test_an_effect_requested_for_the_runtimes_tools_counts_toward_the_class():
    document = with_metadata(execution_class="ephemeral")
    document["tools"] = document["tools"][:1]
    document["requires"] = {"effects": ["sandbox_execute"]}
    assert spec.effects(document) == {"remote_read", "sandbox_execute"}
    assert "sandbox_execute, which needs at least durable" in spec.problems(document)[0]


@pytest.mark.parametrize(
    ("entry", "says"),
    [
        ({"name": "look", "effect": "remote_read", "timeout_seconds": 30}, "states no toolset"),
        ({"name": "look", "effect": "remote_read", "toolset": "monitoring"}, "no timeout_seconds"),
        (
            {"name": "look", "effect": "remote_read", "toolset": "Mon", "timeout_seconds": 30},
            "states no toolset",
        ),
        (
            {"name": "look", "effect": "remote_read", "toolset": "m", "timeout_seconds": True},
            "no timeout_seconds",
        ),
        (
            {"name": "look", "effect": "remote_read", "toolset": "m", "timeout_seconds": 0},
            "no timeout_seconds",
        ),
        (
            {
                "name": "look",
                "effect": "remote_read",
                "toolset": "m",
                "timeout_seconds": MAX_TIMEOUT_SECONDS + 1,
            },
            f"from 1 to {MAX_TIMEOUT_SECONDS}",
        ),
        (
            {
                "name": "look",
                "effect": "remote_read",
                "toolset": "m",
                "timeout_seconds": 5,
                "retry_safety": "safe",
            },
            "tools[0].retry_safety is not a field of a tool",
        ),
        ("look", "tools[0] must be a mapping"),
    ],
)
def test_every_tool_states_its_whole_policy_and_nothing_else(entry, says):
    found = spec.problems(manifest(tools=[entry]))
    assert any(says in problem for problem in found), found


def test_a_key_nothing_reads_is_refused():
    assert spec.problems(manifest(toolsets={})) == ["toolsets is not a field of the spec"]


@pytest.mark.parametrize("value", ["demo.types.Advisory", "demo/types.py:Advisory", ":A", 7, None])
def test_the_output_names_a_class(value):
    assert spec.problems(manifest(output=value)) == ["output must name a class as module:Class"]


def test_validate_reports_the_first_problems_and_counts_the_rest():
    document = manifest(tools=[{"name": "look", "effect": "remote_read"}], extra=1)
    del document["metadata"]
    with pytest.raises(spec.SpecError) as refused:
        spec.validate(document)
    message = str(refused.value)
    assert message.startswith("extra is not a field of the spec; metadata is missing")
    assert message.endswith("(and 2 more)")


async def look() -> dict:
    """Look."""
    return {}


async def note() -> dict:
    """Note."""
    return {}


def test_a_tool_states_its_policy_as_the_manifest_lists_it():
    assert Tool(look, "remote_read").policy() == {"name": "look", "effect": "remote_read"}
    assert Tool(look, "remote_read", "monitoring", 30).policy() == {
        "name": "look",
        "effect": "remote_read",
        "toolset": "monitoring",
        "timeout_seconds": 30,
    }


def test_a_toolset_gives_its_tools_one_effect_and_one_timeout():
    tools = toolset("monitoring", "remote_read", [look, note], timeout_seconds=30)
    assert [t.policy() for t in tools] == [
        {"name": "look", "effect": "remote_read", "toolset": "monitoring", "timeout_seconds": 30},
        {"name": "note", "effect": "remote_read", "toolset": "monitoring", "timeout_seconds": 30},
    ]


@pytest.mark.parametrize(
    ("name", "timeout"),
    [("Monitoring", 30), ("", 30), ("a-b", 30), ("m", 0), ("m", 1.5), ("m", True), ("m", 271)],
)
def test_a_tool_refuses_a_policy_that_is_not_one(name, timeout):
    with pytest.raises(ValueError):
        Tool(look, "remote_read", name, timeout)
