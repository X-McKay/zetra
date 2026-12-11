from dataclasses import dataclass
from pathlib import Path

from agent_runtime.context import Context


@dataclass(frozen=True)
class Dependencies:
    """What the tools are built from, so a test can build them from something else."""

    workspace: Path

    @classmethod
    def of(cls, ctx: Context) -> "Dependencies":
        return cls(workspace=ctx.workspace)
