from dataclasses import dataclass


@dataclass(frozen=True)
class Summary:
    """What a session of this agent ends with (`output:` in agent.yaml)."""

    points: tuple[str, ...]
    complete: bool = True
