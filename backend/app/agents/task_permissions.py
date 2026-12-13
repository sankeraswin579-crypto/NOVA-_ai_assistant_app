"""Deterministic, server-enforced permissions for autonomous coding tasks."""

from __future__ import annotations

import re
from typing import Literal

PermissionMode = Literal["read_only", "workspace_write"]

# Read-only tools may inspect the selected workspace but cannot change it or run
# processes. Keep this allowlist intentionally narrow.
READ_ONLY_TOOL_NAMES = frozenset({
    "read_file",
    "search_files",
    "find_files",
    "get_symbols",
    "list_directory",
    "git_status",
    "git_diff",
    "git_log",
})

_READ_ONLY_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\bread[\s-]?only\b",
    r"\binspect(?:ion)?[\s-]+only\b",
    r"\breview[\s-]+only\b",
    r"\bdo not (?:modify|edit|change|create|write|delete|remove)[^.!?;\n]{0,120}\b(?:files?|code|the project|anything)\b",
    r"\bdon['’]t (?:modify|edit|change|create|write|delete|remove)[^.!?;\n]{0,120}\b(?:files?|code|the project|anything)\b",
    r"\bwithout (?:modifying|editing|changing|creating|writing|deleting) (?:any )?(?:files?|code|anything)\b",
    r"\b(?:do not|don['’]t) (?:make|apply) any (?:file )?changes\b",
    r"\bwithout making any (?:file )?changes\b",
    r"\bno (?:file )?(?:changes|modifications|edits|writes)\b",
))


def resolve_task_permission_mode(
    task_text: str,
    requested_mode: str | None = "auto",
) -> PermissionMode:
    """Resolve the task's immutable permission mode.

    Explicit read-only requests always win. The default ``auto`` mode also
    recognizes clear, global read-only language in the task text. All other
    tasks retain the existing workspace-write workflow for compatibility.
    """
    if requested_mode == "read_only":
        return "read_only"
    text = task_text or ""
    if any(pattern.search(text) for pattern in _READ_ONLY_PATTERNS):
        return "read_only"
    return "workspace_write"


def is_tool_allowed(permission_mode: str, tool_name: str) -> bool:
    """Return whether a tool is allowed under the persisted task permission."""
    if permission_mode == "read_only":
        return tool_name in READ_ONLY_TOOL_NAMES
    return True
