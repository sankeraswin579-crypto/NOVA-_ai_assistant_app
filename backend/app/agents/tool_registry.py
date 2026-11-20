from pathlib import Path
from typing import Any
import subprocess
import shlex

from pydantic import ValidationError

from app.workspace.diff_engine import compute_unified_diff, content_hash
from app.workspace.file_operations import (
    WorkspaceSecurityError,
    list_workspace_directory,
    read_workspace_file,
    resolve_safe_workspace_path,
    sanitize_text_content,
    search_workspace_files,
)
from .tool_schemas import (
    CreateFileInput,
    EditFileInput,
    ListDirectoryInput,
    ReadFileInput,
    SearchFilesInput,
    ToolResult,
)


class ToolRegistry:
    """Provider-independent structured tool execution registry."""

    def __init__(self, workspace_root: str):
        self.workspace_root = workspace_root

    def execute(self, tool_name: str, parameters: dict[str, Any]) -> ToolResult:
        """Validate and execute a tool call within workspace boundaries."""
        dispatch = {
            "read_file": self._execute_read_file,
            "create_file": self._execute_create_file,
            "edit_file": self._execute_edit_file,
            "search_files": self._execute_search_files,
            "list_directory": self._execute_list_directory,
            "run_command": self._execute_run_command,
        }

        handler = dispatch.get(tool_name)
        if not handler:
            return ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=f"Unknown tool '{tool_name}'. Available tools: {list(dispatch.keys())}",
            )

        try:
            return handler(parameters)
        except ValidationError as err:
            return ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=f"Parameter validation failed for '{tool_name}': {err.errors()}",
            )
        except (WorkspaceSecurityError, FileNotFoundError, ValueError, OSError) as err:
            return ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=str(err),
            )

    def _execute_read_file(self, params: dict[str, Any]) -> ToolResult:
        validated = ReadFileInput.model_validate(params)
        data = read_workspace_file(
            self.workspace_root,
            validated.path,
            line_start=validated.line_start,
            line_count=validated.line_count,
        )
        return ToolResult(
            tool="read_file",
            status="success",
            output=data,
            affected_paths=[data["path"]],
        )

    def _execute_create_file(self, params: dict[str, Any]) -> ToolResult:
        validated = CreateFileInput.model_validate(params)
        target = resolve_safe_workspace_path(self.workspace_root, validated.path, allow_create=True)

        if target.exists() and not validated.overwrite:
            return ToolResult(
                tool="create_file",
                status="error",
                output=None,
                error=f"File '{validated.path}' already exists. Specify overwrite=true to replace.",
                affected_paths=[validated.path],
            )

        sanitized, has_sensitive = sanitize_text_content(validated.content)
        if has_sensitive:
            return ToolResult(
                tool="create_file",
                status="error",
                output=None,
                error="Proposed content contains sensitive credentials, keys or tokens.",
                affected_paths=[validated.path],
            )

        diff = compute_unified_diff("", sanitized, validated.path)
        proposal = {
            "path": validated.path.replace("\\", "/"),
            "action": "create",
            "original_content": "",
            "proposed_content": sanitized,
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": "",
            "proposed_hash": diff["proposed_hash"],
            "summary": f"Create {validated.path} ({diff['additions']} lines)",
        }

        return ToolResult(
            tool="create_file",
            status="success",
            output=proposal,
            affected_paths=[proposal["path"]],
        )

    def _execute_edit_file(self, params: dict[str, Any]) -> ToolResult:
        validated = EditFileInput.model_validate(params)
        target = resolve_safe_workspace_path(self.workspace_root, validated.path, allow_create=False)

        if not target.is_file():
            return ToolResult(
                tool="edit_file",
                status="error",
                output=None,
                error=f"'{validated.path}' is not a regular file.",
                affected_paths=[validated.path],
            )

        with open(target, "r", encoding="utf-8", errors="replace") as f:
            original_content = f.read()

        curr_hash = content_hash(original_content)
        if validated.original_content_hash and validated.original_content_hash != curr_hash:
            return ToolResult(
                tool="edit_file",
                status="error",
                output=None,
                error=f"Stale content detected for '{validated.path}'. File has changed since last read.",
                affected_paths=[validated.path],
            )

        sanitized, has_sensitive = sanitize_text_content(validated.proposed_content)
        if has_sensitive:
            return ToolResult(
                tool="edit_file",
                status="error",
                output=None,
                error="Proposed content contains sensitive credentials, keys or tokens.",
                affected_paths=[validated.path],
            )

        diff = compute_unified_diff(original_content, sanitized, validated.path)
        proposal = {
            "path": validated.path.replace("\\", "/"),
            "action": "edit",
            "original_content": original_content,
            "proposed_content": sanitized,
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": curr_hash,
            "proposed_hash": diff["proposed_hash"],
            "summary": f"Modify {validated.path} (+{diff['additions']}, -{diff['deletions']})",
        }

        return ToolResult(
            tool="edit_file",
            status="success",
            output=proposal,
            affected_paths=[proposal["path"]],
        )

    def _execute_search_files(self, params: dict[str, Any]) -> ToolResult:
        validated = SearchFilesInput.model_validate(params)
        data = search_workspace_files(
            self.workspace_root,
            query=validated.query,
            is_regex=validated.is_regex,
            file_pattern=validated.file_pattern,
            max_results=validated.max_results,
        )
        return ToolResult(
            tool="search_files",
            status="success",
            output=data,
            affected_paths=[item["path"] for item in data["results"]],
        )

    def _execute_list_directory(self, params: dict[str, Any]) -> ToolResult:
        validated = ListDirectoryInput.model_validate(params)
        data = list_workspace_directory(
            self.workspace_root,
            relative_path=validated.path,
            depth=validated.depth,
        )
        return ToolResult(
            tool="list_directory",
            status="success",
            output=data,
            affected_paths=[e["path"] for e in data["entries"]],
        )

    def _execute_run_command(self, params: dict[str, Any]) -> ToolResult:
        from .tool_schemas import RunCommandInput, ALLOWED_COMMAND_PREFIXES
        validated = RunCommandInput.model_validate(params)
        cmd = validated.command.strip()
        if not any(cmd.startswith(prefix) for prefix in ALLOWED_COMMAND_PREFIXES):
            return ToolResult(
                tool="run_command",
                status="error",
                output=None,
                error=(
                    f"Command '{cmd}' is not on the allow-list. "
                    f"Permitted prefixes: {', '.join(ALLOWED_COMMAND_PREFIXES)}"
                ),
            )
        try:
            result = subprocess.run(
                shlex.split(cmd),
                capture_output=True,
                text=True,
                timeout=validated.timeout,
                cwd=self.workspace_root,
            )
            output = (result.stdout + result.stderr).strip()
            return ToolResult(
                tool="run_command",
                status="success" if result.returncode == 0 else "error",
                output={"command": cmd, "returncode": result.returncode, "output": output[:8000]},
                error=None if result.returncode == 0 else f"Command exited with code {result.returncode}",
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool="run_command",
                status="error",
                output=None,
                error=f"Command '{cmd}' timed out after {validated.timeout}s.",
            )
        except (OSError, ValueError) as err:
            return ToolResult(
                tool="run_command",
                status="error",
                output=None,
                error=str(err),
            )
