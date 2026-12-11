from agent_runtime.context import Context

from structured_agent.dependencies import Dependencies
from structured_agent.tools import notes, summary


def create_agent(ctx: Context) -> dict:
    deps = Dependencies.of(ctx)
    return {"tools": [*notes.tools(deps), *summary.tools(deps)]}
