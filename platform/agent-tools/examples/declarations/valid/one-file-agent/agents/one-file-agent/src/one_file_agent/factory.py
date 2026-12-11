from agent_runtime.context import Context

from one_file_agent.tools import report


def create_agent(ctx: Context) -> dict:
    return {"tools": [*report.tools(ctx)]}
