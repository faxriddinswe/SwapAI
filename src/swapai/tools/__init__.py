"""Tool layer for API backends (FR-15)."""

from __future__ import annotations

from swapai.tools.approval import AutoDenyApprover, describe_command, describe_write
from swapai.tools.base import (
    ApprovalRequest,
    Approver,
    Tool,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from swapai.tools.command import RunCommandTool
from swapai.tools.fs import ListDirTool, ReadFileTool, SearchTool
from swapai.tools.pathguard import ToolPathError, resolve_inside
from swapai.tools.write import WriteFileTool


def default_tools() -> list[Tool]:
    """The five built-in tools in a stable order."""
    return [ReadFileTool(), ListDirTool(), SearchTool(), WriteFileTool(), RunCommandTool()]


__all__ = [
    "ApprovalRequest",
    "Approver",
    "AutoDenyApprover",
    "ListDirTool",
    "ReadFileTool",
    "RunCommandTool",
    "SearchTool",
    "Tool",
    "ToolContext",
    "ToolPathError",
    "ToolResult",
    "ToolSpec",
    "WriteFileTool",
    "default_tools",
    "describe_command",
    "describe_write",
    "resolve_inside",
]
