# Agent structure

How a platform agent is laid out, what its spec must state, and where each part of the
playbook's reference architecture lives on the Agent Runtime Platform. An agent written to
spec schema 2 (`schema_version: 2` in `agent.yaml`) is held to this page by
`zetra-agents check` and, for the spec itself, by the SDK when it builds the agent in the
image. [Agent authoring](agents.md) covers the commands; this page covers the shape.

## Where each part lives

The playbook describes one repository that holds everything. On this platform the parts are
split between the agent repository, zetra and the cluster, so that an author writes only the
parts that differ from one agent to the next.

| Playbook part | Where it lives | Who owns it |
| --- | --- | --- |
| `agents/<name>/agent.yaml` (Agent Spec) | `agents/<name>/agent.yaml` | the agent's author |
| `factory` | `agents/<name>/src/<package>/factory.py` | the agent's author |
| `dependencies` | `agents/<name>/src/<package>/dependencies.py` (optional) | the agent's author |
| `types` | `agents/<name>/src/<package>/types.py` | the agent's author |
| `instructions/` | `agents/<name>/src/<package>/instructions/` | the agent's author |
| private `tools/` | `agents/<name>/src/<package>/tools/`, one module or package per toolset | the agent's author |
| private `skills/` | `agents/<name>/skills/<skill>/` | the agent's author |
| shared `skills/` | `skills/<skill>/` at the repository root | the repository |
| shared `tools/common` | `agent_runtime` (`report`, `output`), installed in every image | zetra |
| remote tools (MCP servers) | gateway backends, granted under `requires.tools` and reached through `ctx.mcp` | the cluster (Kubani) |
| `evals/` | `agents/<name>/evaluation/suite.yaml`, held to the registry's suite rules and run when a release is delivered | author and zetra |
| `workflows/`, `steps/` | the Session Runner and `agent_runtime.step`: one boundary per exec | zetra |
| `runtime/` | the sandbox image, the gateway and the Agent Policy Service | zetra and the cluster |
| `policy/` | the `Agent` resource (`requires` in `agent.yaml`), its admission and the release policy digest | zetra and the cluster |
| `observability/` | the session record the runner commits at each boundary | zetra |
| capability manifest | the `AgentRelease`: image digest, manifest digest, lock digest, skills and policy digest | zetra and the cluster |

## Layout

```text
agents/<name>/
├── agent.yaml                      the Agent Spec: governance block, tool policies, output, skills
├── pyproject.toml                  the agent's version and dependencies
├── deploy/agent.yaml               the Agent resource, generated from `requires`
├── skills/<skill>/SKILL.md         the agent's own skills (optional)
├── skills.lock                     generated: the digest of every skill the agent lists
├── src/<package>/
│   ├── factory.py                  create_agent: puts the parts together, holds no logic
│   ├── dependencies.py             what the tools are built from (optional)
│   ├── types.py                    the output type, when agent.yaml declares one
│   ├── instructions/base.md        the role and its limits
│   └── tools/                      one module or package per toolset
├── evaluation/suite.yaml           what a release is graded on
├── scenarios/                      scripted sessions for `just run`
└── tests/
```

`examples/declarations/valid/structured-agent` in `platform/agent-tools` is a complete
agent of this shape, and `zetra-agents init` renders the smallest one.

## The spec at schema 2

```yaml
schema_version: 2
name: db-admin
entrypoint: db_admin.factory:create_agent
instructions: db_admin/instructions/base.md
output: db_admin.types:Advisory          # optional
metadata:
  contract_version: 1
  execution_class: durable               # ephemeral | durable
  governance_tier: medium                # low | medium | high | critical
  data_classification: internal          # public | internal | confidential | restricted
model: {backend: llm-main, name: main, max_tokens: 1024, temperature: 0}
tools:                                   # written by `just render` from the code
  - name: inspect_instance
    effect: remote_read
    toolset: monitoring
    timeout_seconds: 30
skills: [postgres-health-check]
requires: {...}                          # the Agent resource: owner, budget, grants, runtime
```

A key the spec does not define is refused, at the top level, in `metadata` and in a tool, so
a field nothing reads cannot pass for a control. What each field does:

| Field | Checked by | What it controls |
| --- | --- | --- |
| `metadata.execution_class` | SDK at build, `check` | An agent with a `workspace_write` or `sandbox_execute` effect must be `durable`; one that only reads may be `ephemeral`. `human_governed` is refused: nothing on the platform holds an action for a person's approval, and a spec may not claim a control that does not exist. |
| `metadata.governance_tier`, `metadata.data_classification` | SDK at build, `check` | The vocabulary only. They are hashed into the release with the rest of the manifest, so a change is a new release that a person approves. Nothing else reads them yet. |
| `tools[].toolset` | SDK at build, `check`, `render --check` | Names the group a tool belongs to; must agree with the code. |
| `tools[].timeout_seconds` | SDK at each tool call | A tool that runs longer is stopped and its result is `{"error": "timeout"}`. From 1 to 270. |
| `output` | SDK at completion, `check` | The session completes only when `workspace/output.json` is a valid instance of the class. |
| `skills` | `check`, the image build, SDK at build | Each listed skill is pinned by digest in `skills.lock`. |
| `requires.owner`, `requires.budget` | `check`, the platform's Agent admission | The owner and the token budget are fields of the Agent resource. The image never sees them. |

The rules of the spec are stated once, in `agent_runtime.spec`. `check` reads them from the
SDK, so it needs the workspace installed (`just setup`); without the SDK it fails and says
so.

## Tools

A tool states its whole policy where it is defined, and `just render` copies it to
`agent.yaml`:

```python
from agent_runtime.context import Context
from agent_runtime.tools import Tool, toolset


def tools(ctx: Context) -> list[Tool]:
    async def list_pods(namespace: str) -> dict:
        """List the pods of a namespace."""
        return await ctx.mcp("kubernetes", "pods_list_in_namespace", {"namespace": namespace})

    return toolset("cluster", "remote_read", [list_pods], timeout_seconds=30)
```

The factory only assembles: `return {"tools": [*cluster.tools(ctx), *report.tools(ctx)]}`.
Effects are `workspace_read`, `workspace_write` and `remote_read`. Remote writes are not
offered, so there is no retry-safety field to state.

## Skills

A skill used by one agent lives in `agents/<name>/skills/`; one used by several lives in
`skills/` at the repository root. A name may not be both, and a directory under the agent's
`skills/` that `agent.yaml` does not list is refused. For an agent at schema 2, `SKILL.md`
states `metadata.owner` and `metadata.version` (a semantic version), and `check` notes,
without failing, a skill that lacks one of the sections `Use this skill when`, `Do not use
this skill when`, `Procedure`, `Safety constraints` and `Completion criteria`.

## Typed output

```python
@dataclass(frozen=True)
class Advisory:
    status: Literal["healthy", "attention"]
    findings: tuple[str, ...]
```

A tool writes it with `agent_runtime.output.write(ctx.workspace, Advisory(...))`. The types
are the standard library's: text, numbers, booleans, `None`, `Literal`, lists, tuples,
mappings with text keys, unions of these and dataclasses built from them. Validation is
strict, and a refusal names the field and its type, never the value. The file stays in the
workspace beside `report.md`; the Session Runner does not yet return it to the caller.

## Agents at schema 1

Every agent with code is held to schema 2. The exceptions are the conformance fixtures and
rehearsal agents named in `SCHEMA_ONE` (`zetra_agents/layout.py`), which test the platform
and whose manifests are hashed into the releases its qualification pinned. Nothing is added
to that set. To move an agent: rename `agent.py` to `factory.py`, move each group of tools to
a module under `tools/` with a toolset and a timeout, add the `metadata` block, set
`schema_version: 2`, run `just render`, and give the agent a new version.

## What is not here

- **Risk assessment.** The playbook's `risk_assessment` reference is not a field; the
  governance tier stands alone until there is a place to keep assessments.
- **Human approval.** `human_governed` is refused, as above.
- **Evaluation named by the spec.** The suite is in the agent's directory and is run for
  each release; the spec does not name it.
