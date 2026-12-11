"""What the runtime hands an agent's factory: the typed dependencies every agent has.

`create_agent(ctx)` receives a `Context`. It is the only way an agent reaches its
workspace and the gateway, and it cannot be changed: an agent that needs more (a clock, an
evidence store) builds its own dependencies from it in `dependencies.py`.
"""

from __future__ import annotations

import pathlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agent_runtime.spec import Metadata

Mcp = Callable[..., Awaitable[dict]]


@dataclass(frozen=True)
class Context:
    workspace: pathlib.Path  # the session's own directory: reports, evidence and the output
    instructions: str  # the text of the manifest's instructions file
    mcp: Mcp  # `await mcp(backend, tool, arguments)`: one granted MCP tool through the gateway
    name: str = ""  # the agent's name, as the manifest states it
    metadata: Metadata | None = None  # the governance block; None for a schema 1 manifest
