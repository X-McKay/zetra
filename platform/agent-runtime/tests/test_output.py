"""A typed output: the dataclass a manifest names, held to its type in `output.json`."""

import dataclasses
import datetime
import json
from dataclasses import dataclass, field
from typing import Literal

import pytest

from agent_runtime import output
from agent_runtime.output import OutputError

SECRET = "value-that-must-not-be-echoed-7c1"


@dataclass(frozen=True)
class Observation:
    check: str
    rows: int
    ratio: float | None = None


@dataclass(frozen=True)
class Advisory:
    status: Literal["healthy", "attention"]
    observations: tuple[Observation, ...]
    notes: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    reviewed: bool = False


@dataclass(frozen=True)
class Checked:
    count: int

    def __post_init__(self) -> None:
        if self.count < 0:
            raise ValueError(f"negative {SECRET}")


@dataclass
class Stamped:
    at: datetime.datetime


@dataclass
class Tagged:
    tags: set[str]


@dataclass
class Unreadable:
    value: "NotDefinedAnywhere"  # noqa: F821 - the point of the test


ADVISORY = Advisory(
    "attention",
    (Observation("connections", 3, 0.5), Observation("blocking", 0)),
    ["one"],
    {"idle": 2},
    True,
)


def test_an_output_is_written_and_read_back_as_the_same_value(tmp_path):
    assert output.write(tmp_path, ADVISORY) == {"path": "output.json"}
    document = json.loads((tmp_path / "output.json").read_text())
    assert document["observations"][1] == {"check": "blocking", "rows": 0, "ratio": None}
    assert output.read(tmp_path, Advisory) == ADVISORY


def test_a_field_with_a_default_may_be_left_out_and_one_without_may_not():
    value = output.validate(Advisory, {"status": "healthy", "observations": []})
    assert value == Advisory("healthy", ())
    with pytest.raises(OutputError, match=r"^output\.observations is missing$"):
        output.validate(Advisory, {"status": "healthy"})


@pytest.mark.parametrize(
    ("document", "says"),
    [
        ({"status": "unknown", "observations": []}, "output.status must be one of the values"),
        ({"status": SECRET, "observations": []}, "output.status must be one of the values"),
        ({"status": "healthy", "observations": {}}, "output.observations must be a list"),
        (
            {"status": "healthy", "observations": [{"check": "a", "rows": True}]},
            "output.observations[0].rows must be a whole number",
        ),
        (
            {"status": "healthy", "observations": [{"check": "a", "rows": "3"}]},
            "output.observations[0].rows must be a whole number",
        ),
        (
            {"status": "healthy", "observations": [{"check": "a", "rows": 1, "ratio": "x"}]},
            "output.observations[0].ratio must be a number or null",
        ),
        (
            {"status": "healthy", "observations": [{"check": 7, "rows": 1}]},
            "output.observations[0].check must be text",
        ),
        ({"status": "healthy", "observations": [], "reviewed": 1}, "reviewed must be a boolean"),
        ({"status": "healthy", "observations": [], "counts": {"a": "b"}}, "output.counts{}"),
        ({"status": "healthy", "observations": [], SECRET: 1}, "a key that is not a field"),
        (["healthy"], "output must be a mapping"),
    ],
)
def test_a_value_that_is_not_the_type_is_refused_without_echoing_it(document, says):
    with pytest.raises(OutputError) as refused:
        output.validate(Advisory, document)
    assert says in str(refused.value)
    assert SECRET not in str(refused.value)


def test_a_number_may_be_whole_where_a_fraction_is_allowed_and_must_be_finite():
    assert output.validate(float, 3) == 3.0 and type(output.validate(float, 3)) is float
    for value in (float("nan"), float("inf"), True):
        with pytest.raises(OutputError, match="finite number"):
            output.validate(float, value)


def test_what_the_class_itself_refuses_is_refused_without_its_message():
    assert output.validate(Checked, {"count": 1}) == Checked(1)
    with pytest.raises(OutputError) as refused:
        output.validate(Checked, {"count": -1})
    assert str(refused.value) == "output was refused by Checked"


@pytest.mark.parametrize(
    ("cls", "says"),
    [
        (Stamped, "output.at has a type an output cannot hold"),
        (Tagged, "output.tags has a type an output cannot hold"),
        (Unreadable, "the field types of Unreadable cannot be read"),
    ],
)
def test_a_class_with_a_field_json_cannot_hold_is_not_an_output_type(cls, says):
    with pytest.raises(OutputError, match=says):
        output.supported(cls)


def test_write_refuses_what_is_not_its_own_type_and_writes_nothing(tmp_path):
    with pytest.raises(OutputError, match="output.status"):
        output.write(tmp_path, Advisory(SECRET, ()))
    with pytest.raises(OutputError, match="instance of a dataclass"):
        output.write(tmp_path, {"status": "healthy"})
    with pytest.raises(OutputError, match="over 65536 bytes"):
        output.write(tmp_path, Advisory("healthy", (), ["x" * 70_000]))
    assert not (tmp_path / "output.json").exists()


def test_write_never_writes_through_a_link(tmp_path):
    (tmp_path / "state.json").write_text("kept")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "output.json").symlink_to(tmp_path / "state.json")
    output.write(workspace, ADVISORY)
    assert (tmp_path / "state.json").read_text() == "kept"
    assert not (workspace / "output.json").is_symlink()


def test_read_refuses_a_missing_linked_oversized_or_malformed_file(tmp_path):
    with pytest.raises(OutputError, match="was not written"):
        output.read(tmp_path, Advisory)
    (tmp_path / "elsewhere").write_text("{}")
    (tmp_path / "output.json").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OutputError, match="was not written"):
        output.read(tmp_path, Advisory)
    (tmp_path / "output.json").unlink()
    (tmp_path / "output.json").write_text("{" + SECRET)
    with pytest.raises(OutputError, match="is not JSON") as refused:
        output.read(tmp_path, Advisory)
    assert SECRET not in str(refused.value)
    (tmp_path / "output.json").write_text(" " * 70_000)
    with pytest.raises(OutputError, match="over 65536 bytes"):
        output.read(tmp_path, Advisory)


def test_resolve_finds_a_dataclass_and_refuses_anything_else():
    assert output.resolve("tests.test_output:Advisory") is Advisory
    for reference, says in [
        ("tests.test_output:Missing", "cannot be imported"),
        ("tests.no_such_module:Advisory", "cannot be imported"),
        ("tests.test_output:SECRET", "is not a dataclass"),
        ("tests.test_output:Stamped", "cannot hold"),
    ]:
        with pytest.raises(OutputError, match=says):
            output.resolve(reference)


def test_completion_needs_a_valid_output(tmp_path):
    reference = "tests.test_output:Advisory"
    assert output.completion_problem(tmp_path, reference) == "output.json was not written"
    output.write(tmp_path, ADVISORY)
    assert output.completion_problem(tmp_path, reference) is None
    (tmp_path / "output.json").write_text('{"status": "healthy"}')
    assert output.completion_problem(tmp_path, reference) == "output.observations is missing"


def test_the_json_schema_of_an_output_type():
    schema = output.json_schema(Advisory)
    assert schema["required"] == ["status", "observations"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["status"] == {"enum": ["healthy", "attention"]}
    item = schema["properties"]["observations"]["items"]
    assert item["properties"]["ratio"] == {"anyOf": [{"type": "number"}, {"type": "null"}]}
    assert schema["properties"]["counts"] == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }


def test_plain_keeps_only_what_the_class_takes():
    assert dataclasses.asdict(ADVISORY)["status"] == output.plain(ADVISORY)["status"]
    assert output.plain(ADVISORY)["observations"][0] == {
        "check": "connections",
        "rows": 3,
        "ratio": 0.5,
    }
