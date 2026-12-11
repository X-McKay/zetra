from agent_runtime.context import Context
from agent_runtime.report import report_tool
from agent_runtime.tools import Tool


def tools(ctx: Context) -> list[Tool]:
    return [report_tool(ctx.workspace, toolset="report", timeout_seconds=10)]
