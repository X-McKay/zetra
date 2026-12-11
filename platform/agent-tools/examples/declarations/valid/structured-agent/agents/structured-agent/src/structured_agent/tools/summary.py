from agent_runtime import output
from agent_runtime.tools import Tool, toolset

from structured_agent.dependencies import Dependencies
from structured_agent.types import Summary


def tools(deps: Dependencies) -> list[Tool]:
    async def write_summary(points: list[str]) -> dict:
        """Write the summary: one line for each point the notes make."""
        return output.write(deps.workspace, Summary(points=tuple(points)))

    return toolset("summary", "workspace_write", [write_summary], timeout_seconds=10)
