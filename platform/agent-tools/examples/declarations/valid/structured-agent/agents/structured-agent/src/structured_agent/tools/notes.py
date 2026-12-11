from agent_runtime.tools import Tool, toolset

from structured_agent.dependencies import Dependencies


def tools(deps: Dependencies) -> list[Tool]:
    async def read_notes() -> dict:
        """Read the notes in the workspace."""
        path = deps.workspace / "notes.md"
        return {"notes": path.read_text() if path.is_file() else ""}

    return toolset("notes", "workspace_read", [read_notes], timeout_seconds=5)
