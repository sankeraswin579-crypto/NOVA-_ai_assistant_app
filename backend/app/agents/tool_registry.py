import ast
from difflib import SequenceMatcher, get_close_matches
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from pydantic import ValidationError

from app.repo_intel import build_repository_index
from app.workspace.diff_engine import compute_unified_diff, content_hash
from app.workspace.file_operations import (
    WorkspaceSecurityError,
    find_workspace_files,
    list_workspace_directory,
    read_workspace_file,
    resolve_safe_workspace_path,
    sanitize_text_content,
    search_workspace_files,
)
from .task_permissions import is_tool_allowed
from .tool_schemas import (
    ALLOWED_COMMAND_PREFIXES,
    CreateFileInput,
    DeleteFileInput,
    EditFileInput,
    FindFilesInput,
    GetSymbolsInput,
    GitDiffInput,
    GitLogInput,
    GitStatusInput,
    ListDirectoryInput,
    PatchFileInput,
    ReadFileInput,
    RunCommandInput,
    SearchFilesInput,
    TOOL_INPUT_MODELS,
    ToolResult,
)

_SAFE_ENV_KEYS = {
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "VIRTUAL_ENV",
    "NODE_ENV",
    "DISABLE_SQLALCHEMY_CEXT_RUNTIME",
    "LANG",
    "LC_ALL",
}


def _safe_subprocess_env() -> dict[str, str]:
    """Return a minimal environment excluding API keys, tokens, and Nova secrets."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if upper in _SAFE_ENV_KEYS and not any(
            marker in upper for marker in ("SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "API_KEY", "PRIVATE_KEY")
        ):
            env[key] = val
    return env


def _is_allowlisted_command(cmd: str) -> bool:
    return any(cmd == prefix or cmd.startswith(prefix + " ") for prefix in ALLOWED_COMMAND_PREFIXES)


class ToolRegistry:
    """Provider-independent structured tool execution registry."""

    def __init__(
        self,
        workspace_root: str,
        proposals_overlay: dict[str, dict[str, Any]] | None = None,
        permission_mode: str = "workspace_write",
    ):
        self.workspace_root = workspace_root
        self.proposals_overlay = proposals_overlay if proposals_overlay is not None else {}
        self.permission_mode = permission_mode if permission_mode in {"read_only", "workspace_write"} else "workspace_write"

    def execute(self, tool_name: str, parameters: dict[str, Any]) -> ToolResult:
        """Validate and execute a tool call within workspace boundaries."""
        dispatch = {
            "read_file": (self._execute_read_file, TOOL_INPUT_MODELS["read_file"]),
            "create_file": (self._execute_create_file, TOOL_INPUT_MODELS["create_file"]),
            "edit_file": (self._execute_edit_file, TOOL_INPUT_MODELS["edit_file"]),
            "patch_file": (self._execute_patch_file, TOOL_INPUT_MODELS["patch_file"]),
            "delete_file": (self._execute_delete_file, TOOL_INPUT_MODELS["delete_file"]),
            "search_files": (self._execute_search_files, TOOL_INPUT_MODELS["search_files"]),
            "find_files": (self._execute_find_files, TOOL_INPUT_MODELS["find_files"]),
            "get_symbols": (self._execute_get_symbols, TOOL_INPUT_MODELS["get_symbols"]),
            "list_directory": (self._execute_list_directory, TOOL_INPUT_MODELS["list_directory"]),
            "run_command": (self._execute_run_command, TOOL_INPUT_MODELS["run_command"]),
            "git_status": (self._execute_git_status, TOOL_INPUT_MODELS["git_status"]),
            "git_diff": (self._execute_git_diff, TOOL_INPUT_MODELS["git_diff"]),
            "git_log": (self._execute_git_log, TOOL_INPUT_MODELS["git_log"]),
        }

        entry = dispatch.get(tool_name)
        if entry and not is_tool_allowed(self.permission_mode, tool_name):
            return ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=(
                    f"Permission denied: this task is read-only. '{tool_name}' cannot modify the workspace "
                    "or execute commands. The task was stopped without running the requested operation."
                ),
            )
        if not entry:
            return ToolResult(
                tool=tool_name,
                status="error",
                output=None,
                error=f"Unknown tool '{tool_name}'. Available tools: {list(dispatch.keys())}",
            )

        handler, schema = entry
        try:
            validated = schema.model_validate(parameters)
            return handler(validated.model_dump(exclude_none=True))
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

    @staticmethod
    def _validate_source(path: str, content: str) -> str | None:
        if Path(path).suffix.lower() == ".py":
            try:
                ast.parse(content, filename=path)
            except SyntaxError as error:
                return f"Generated Python is invalid at line {error.lineno}: {error.msg}."
        return None

    def _normalize_rel(self, rel_path: str) -> str:
        return rel_path.replace("\\", "/").strip().lstrip("./")

    def _read_disk_or_overlay(self, rel_path: str, allow_missing: bool = False) -> tuple[str, str, bool]:
        """Return (disk_original_content, current_effective_content, exists_on_disk)."""
        norm = self._normalize_rel(rel_path)
        target = resolve_safe_workspace_path(self.workspace_root, norm, allow_create=True)
        exists_on_disk = target.exists() and target.is_file()
        disk_content = ""
        if exists_on_disk:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                disk_content = f.read()
        elif not allow_missing and norm not in self.proposals_overlay:
            parent = target.parent
            nearby = []
            if parent.is_dir():
                nearby = get_close_matches(target.name, [item.name for item in parent.iterdir()], n=3, cutoff=0.45)
            suggestion = f" Similar path: '{parent.joinpath(nearby[0]).relative_to(Path(self.workspace_root).resolve()).as_posix()}'." if nearby else ""
            raise FileNotFoundError(
                f"File '{norm}' does not exist in workspace.{suggestion} Use list_directory or search_files to locate the correct path."
            )

        staged = self.proposals_overlay.get(norm)
        if staged and not staged.get("_applied_in_loop"):
            if staged.get("action") == "delete":
                return disk_content, "", exists_on_disk
            return staged.get("original_content", disk_content), staged.get("proposed_content", disk_content), exists_on_disk

        return disk_content, disk_content, exists_on_disk

    def _execute_read_file(self, params: dict[str, Any]) -> ToolResult:
        validated = ReadFileInput.model_validate(params)
        norm = self._normalize_rel(validated.path)
        disk_path = resolve_safe_workspace_path(self.workspace_root, norm, allow_create=True)
        if disk_path.exists() and not disk_path.is_file():
            raise WorkspaceSecurityError(f"Path '{norm}' is not a regular file.")
        staged = self.proposals_overlay.get(norm)
        if staged is not None and not staged.get("_applied_in_loop"):
            # Validate boundary even when reading from overlay
            resolve_safe_workspace_path(self.workspace_root, norm, allow_create=True)
            if staged.get("action") == "delete":
                return ToolResult(
                    tool="read_file",
                    status="error",
                    output=None,
                    error=f"File '{norm}' is staged for deletion.",
                    affected_paths=[norm],
                )
            content = staged.get("proposed_content", "")
            lines = content.splitlines(keepends=True)
            total_lines = len(lines)
            start = max(1, validated.line_start) if validated.line_start else 1
            count = validated.line_count if validated.line_count is not None else total_lines
            sliced = lines[start - 1 : start - 1 + count]
            return ToolResult(
                tool="read_file",
                status="success",
                output={
                    "path": norm,
                    "content": "".join(sliced),
                    "total_lines": total_lines,
                    "line_start": start,
                    "line_count": len(sliced),
                    "truncated": len(sliced) < total_lines,
                    "contains_sensitive_data": False,
                    "staged": True,
                },
                affected_paths=[norm],
            )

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
        norm = self._normalize_rel(validated.path)
        target = resolve_safe_workspace_path(self.workspace_root, norm, allow_create=True)

        exists_on_disk = target.exists()
        if exists_on_disk and not target.is_file():
            return ToolResult(tool="create_file", status="error", output=None,
                              error=f"Path '{norm}' exists and is not a regular file.", affected_paths=[norm])
        staged = self.proposals_overlay.get(norm)
        staged_create = staged is not None and staged.get("action") == "create" and not exists_on_disk
        if (exists_on_disk or (staged and staged.get("action") != "delete" and not staged_create)) and not validated.overwrite:
            return ToolResult(
                tool="create_file",
                status="error",
                output=None,
                error=f"File '{norm}' already exists. Specify overwrite=true or use edit_file/patch_file.",
                affected_paths=[norm],
            )

        sanitized, has_sensitive = sanitize_text_content(validated.content)
        if has_sensitive:
            return ToolResult(
                tool="create_file",
                status="error",
                output=None,
                error="Proposed content contains sensitive credentials, keys or tokens.",
                affected_paths=[norm],
            )

        syntax_error = self._validate_source(norm, sanitized)
        if syntax_error:
            return ToolResult(tool="create_file", status="error", output=None, error=syntax_error, affected_paths=[norm])

        orig_content = ""
        orig_hash = ""
        action = "create"
        if exists_on_disk and target.is_file():
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                orig_content = f.read()
            orig_hash = content_hash(orig_content)
            action = "edit"

        diff = compute_unified_diff(orig_content, sanitized, norm)
        proposal = {
            "path": norm,
            "action": action,
            "overwrite": validated.overwrite,
            "original_content": orig_content,
            "proposed_content": sanitized,
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": orig_hash,
            "proposed_hash": diff["proposed_hash"],
            "summary": f"{'Overwrite' if action == 'edit' else 'Create'} {norm} (+{diff['additions']}, -{diff['deletions']})",
        }

        return ToolResult(
            tool="create_file",
            status="success",
            output=proposal,
            affected_paths=[norm],
        )

    def _execute_edit_file(self, params: dict[str, Any]) -> ToolResult:
        validated = EditFileInput.model_validate(params)
        norm = self._normalize_rel(validated.path)
        disk_original, current_effective, exists_on_disk = self._read_disk_or_overlay(norm, allow_missing=False)

        if exists_on_disk:
            target = resolve_safe_workspace_path(self.workspace_root, norm, allow_create=False)
            if not target.is_file():
                return ToolResult(
                    tool="edit_file",
                    status="error",
                    output=None,
                    error=f"'{norm}' is not a regular file.",
                    affected_paths=[norm],
                )

        curr_disk_hash = content_hash(disk_original) if exists_on_disk else ""
        curr_effective_hash = content_hash(current_effective)
        if validated.original_content_hash and validated.original_content_hash not in (curr_disk_hash, curr_effective_hash):
            return ToolResult(
                tool="edit_file",
                status="error",
                output=None,
                error=f"Stale content detected for '{norm}'. File has changed since last read.",
                affected_paths=[norm],
            )

        sanitized, has_sensitive = sanitize_text_content(validated.proposed_content)
        if has_sensitive:
            return ToolResult(
                tool="edit_file",
                status="error",
                output=None,
                error="Proposed content contains sensitive credentials, keys or tokens.",
                affected_paths=[norm],
            )

        syntax_error = self._validate_source(norm, sanitized)
        if syntax_error:
            return ToolResult(tool="edit_file", status="error", output=None, error=syntax_error, affected_paths=[norm])

        action = "edit" if exists_on_disk else "create"
        diff = compute_unified_diff(disk_original, sanitized, norm)
        proposal = {
            "path": norm,
            "action": action,
            "original_content": disk_original,
            "proposed_content": sanitized,
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": curr_disk_hash,
            "proposed_hash": diff["proposed_hash"],
            "summary": f"Modify {norm} (+{diff['additions']}, -{diff['deletions']})",
        }

        return ToolResult(
            tool="edit_file",
            status="success",
            output=proposal,
            affected_paths=[norm],
        )

    def _execute_patch_file(self, params: dict[str, Any]) -> ToolResult:
        validated = PatchFileInput.model_validate(params)
        norm = self._normalize_rel(validated.path)
        disk_original, current_effective, exists_on_disk = self._read_disk_or_overlay(norm, allow_missing=False)

        curr_disk_hash = content_hash(disk_original) if exists_on_disk else ""
        curr_effective_hash = content_hash(current_effective)
        if validated.original_content_hash and validated.original_content_hash not in (curr_disk_hash, curr_effective_hash):
            return ToolResult(
                tool="patch_file",
                status="error",
                output=None,
                error=f"Stale content detected for '{norm}'. File has changed since last read.",
                affected_paths=[norm],
            )

        occurrences = current_effective.count(validated.search)
        updated: str | None = None
        if occurrences > 1 and not validated.replace_all:
            return ToolResult(
                tool="patch_file",
                status="error",
                output=None,
                error=(
                    f"Search block matched {occurrences} locations in '{norm}'. "
                    "Provide more surrounding context or set replace_all=true."
                ),
                affected_paths=[norm],
            )
        if occurrences > 0:
            updated = (
                current_effective.replace(validated.search, validated.replace)
                if validated.replace_all
                else current_effective.replace(validated.search, validated.replace, 1)
            )
        else:
            # Tolerate line-ending (\r\n vs \n) and trailing-whitespace differences if unambiguous.
            updated = self._try_whitespace_tolerant_patch(
                current_effective,
                validated.search,
                validated.replace,
                replace_all=validated.replace_all,
            )
            if updated is None:
                hint = self._closest_patch_hint(current_effective, validated.search)
                return ToolResult(
                    tool="patch_file",
                    status="error",
                    output=None,
                    error=f"Search block not found in '{norm}'. {hint}",
                    affected_paths=[norm],
                )

        sanitized, has_sensitive = sanitize_text_content(updated)
        if has_sensitive:
            return ToolResult(
                tool="patch_file",
                status="error",
                output=None,
                error="Proposed patch contains sensitive credentials, keys or tokens.",
                affected_paths=[norm],
            )

        syntax_error = self._validate_source(norm, sanitized)
        if syntax_error:
            return ToolResult(tool="patch_file", status="error", output=None, error=syntax_error, affected_paths=[norm])

        action = "edit" if exists_on_disk else "create"
        diff = compute_unified_diff(disk_original, sanitized, norm)
        proposal = {
            "path": norm,
            "action": action,
            "original_content": disk_original,
            "proposed_content": sanitized,
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": curr_disk_hash,
            "proposed_hash": diff["proposed_hash"],
            "summary": f"Patch {norm} (+{diff['additions']}, -{diff['deletions']})",
        }

        return ToolResult(
            tool="patch_file",
            status="success",
            output=proposal,
            affected_paths=[norm],
        )

    def _execute_delete_file(self, params: dict[str, Any]) -> ToolResult:
        validated = DeleteFileInput.model_validate(params)
        norm = self._normalize_rel(validated.path)
        target = resolve_safe_workspace_path(self.workspace_root, norm, allow_create=False)
        if not target.is_file():
            return ToolResult(
                tool="delete_file",
                status="error",
                output=None,
                error=f"'{norm}' is not a regular file.",
                affected_paths=[norm],
            )

        with open(target, "r", encoding="utf-8", errors="replace") as f:
            original_content = f.read()

        curr_hash = content_hash(original_content)
        if validated.original_content_hash and validated.original_content_hash != curr_hash:
            return ToolResult(
                tool="delete_file",
                status="error",
                output=None,
                error=f"Stale content detected for '{norm}'. File has changed since last read.",
                affected_paths=[norm],
            )

        diff = compute_unified_diff(original_content, "", norm)
        proposal = {
            "path": norm,
            "action": "delete",
            "original_content": original_content,
            "proposed_content": "",
            "unified_diff": diff["unified_diff"],
            "additions": diff["additions"],
            "deletions": diff["deletions"],
            "original_hash": curr_hash,
            "proposed_hash": "",
            "summary": f"Delete {norm} (-{diff['deletions']} lines)",
        }

        return ToolResult(
            tool="delete_file",
            status="success",
            output=proposal,
            affected_paths=[norm],
        )

    @staticmethod
    def _try_whitespace_tolerant_patch(content: str, search: str, replace: str, *, replace_all: bool) -> str | None:
        search_lines = [line.rstrip() for line in search.replace("\r\n", "\n").splitlines()]
        if not search_lines:
            return None
        file_lines = content.splitlines(keepends=True)
        norm_file_lines = [line.rstrip("\r\n").rstrip() for line in file_lines]
        window = len(search_lines)
        match_indices = [
            idx for idx in range(len(norm_file_lines) - window + 1)
            if norm_file_lines[idx : idx + window] == search_lines
        ]
        if not match_indices:
            return None
        if len(match_indices) > 1 and not replace_all:
            return None
        newline = "\r\n" if "\r\n" in content else "\n"
        replace_block = replace.replace("\r\n", "\n").replace("\n", newline)
        # Preserve trailing newline if the replaced slice ended with one
        result_lines = list(file_lines)
        for idx in reversed(match_indices):
            had_trailing_nl = file_lines[idx + window - 1].endswith(("\n", "\r"))
            rep = replace_block + (newline if had_trailing_nl and not replace_block.endswith(("\n", "\r")) else "")
            result_lines[idx : idx + window] = [rep]
        return "".join(result_lines)

    @staticmethod
    def _closest_patch_hint(content: str, search: str) -> str:
        file_lines = content.splitlines()
        search_lines = [line.strip() for line in search.splitlines() if line.strip()]
        if not file_lines or not search_lines:
            return "Read the file again and provide exact matching text."
        target_first = search_lines[0]
        window = max(1, min(len(search_lines), 6))
        best_ratio = 0.0
        best_start = 0
        for idx in range(len(file_lines)):
            candidate = file_lines[idx].strip()
            ratio = SequenceMatcher(None, target_first, candidate).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_start = idx
        if best_ratio < 0.45:
            return "Read the file again and provide exact matching text."
        start = max(0, best_start - 1)
        end = min(len(file_lines), best_start + window + 1)
        excerpt = "\n".join(f"L{i + 1}: {file_lines[i]}" for i in range(start, end))
        return f"Closest lines around L{start + 1}-L{end}:\n{excerpt[:600]}"

    def _execute_find_files(self, params: dict[str, Any]) -> ToolResult:
        validated = FindFilesInput.model_validate(params)
        data = find_workspace_files(
            self.workspace_root,
            pattern=validated.pattern,
            relative_path=validated.path,
            max_results=validated.max_results,
        )
        return ToolResult(
            tool="find_files",
            status="success",
            output=data,
            affected_paths=[item["path"] for item in data["files"]],
        )

    def _execute_get_symbols(self, params: dict[str, Any]) -> ToolResult:
        validated = GetSymbolsInput.model_validate(params)
        norm = self._normalize_rel(validated.path)
        _, current_effective, _ = self._read_disk_or_overlay(norm, allow_missing=False)
        sanitized, _ = sanitize_text_content(current_effective)
        index = build_repository_index([{"path": norm, "content": sanitized[:200000]}])
        entry = index["files"][0] if index.get("files") else {}
        return ToolResult(
            tool="get_symbols",
            status="success",
            output={
                "path": norm,
                "language": entry.get("language", "unknown"),
                "lines": entry.get("lines", len(sanitized.splitlines())),
                "symbols": entry.get("symbols", []),
                "imports": entry.get("imports", []),
            },
            affected_paths=[norm],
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

    def _run_subprocess(self, args: list[str], timeout: int) -> tuple[int, str]:
        executable = args[0]
        if executable in ("python", "python3"):
            resolved = sys.executable or shutil.which(executable)
        else:
            resolved = shutil.which(executable)
        if not resolved:
            raise FileNotFoundError(f"Executable '{executable}' was not found on PATH.")

        result = subprocess.run(
            [resolved, *args[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=self.workspace_root,
            env=_safe_subprocess_env(),
            shell=False,
        )
        combined = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        sanitized, _ = sanitize_text_content(combined.strip())
        return result.returncode, sanitized[:12000]

    def _execute_run_command(self, params: dict[str, Any]) -> ToolResult:
        validated = RunCommandInput.model_validate(params)
        cmd = validated.command.strip()
        if not _is_allowlisted_command(cmd):
            return ToolResult(
                tool="run_command",
                status="error",
                output=None,
                error=(
                    f"Command '{cmd}' is not on the allow-list. "
                    f"Permitted prefixes: {', '.join(ALLOWED_COMMAND_PREFIXES)}"
                ),
            )
        return ToolResult(
            tool="run_command",
            status="approval_required",
            output={"command": cmd, "timeout": validated.timeout},
            error="This command must be approved and run by Nova Desktop.",
        )

    def _execute_git_status(self, params: dict[str, Any]) -> ToolResult:
        validated = GitStatusInput.model_validate(params)
        args = ["git", "status", "--porcelain=v1", "-b"]
        if not validated.include_untracked:
            args.append("--untracked-files=no")
        try:
            returncode, output = self._run_subprocess(args, timeout=15)
            if returncode != 0:
                return ToolResult(tool="git_status", status="error", output=output, error=output or "Git status failed.")
            return ToolResult(tool="git_status", status="success", output={"status": output})
        except (OSError, FileNotFoundError, subprocess.TimeoutExpired) as err:
            return ToolResult(tool="git_status", status="error", output=None, error=str(err))

    def _execute_git_diff(self, params: dict[str, Any]) -> ToolResult:
        validated = GitDiffInput.model_validate(params)
        args = ["git", "diff"]
        if validated.staged:
            args.append("--cached")
        if validated.path:
            norm = self._normalize_rel(validated.path)
            resolve_safe_workspace_path(self.workspace_root, norm, allow_create=True)
            args.extend(["--", norm])
        try:
            returncode, output = self._run_subprocess(args, timeout=20)
            if returncode != 0:
                return ToolResult(tool="git_diff", status="error", output=output, error=output or "Git diff failed.")
            return ToolResult(
                tool="git_diff",
                status="success",
                output={"diff": output or "(no changes)"},
                affected_paths=[validated.path] if validated.path else [],
            )
        except (OSError, FileNotFoundError, subprocess.TimeoutExpired) as err:
            return ToolResult(tool="git_diff", status="error", output=None, error=str(err))

    def _execute_git_log(self, params: dict[str, Any]) -> ToolResult:
        validated = GitLogInput.model_validate(params)
        args = ["git", "log", f"-n{validated.limit}", "--oneline"]
        try:
            returncode, output = self._run_subprocess(args, timeout=15)
            if returncode != 0:
                return ToolResult(tool="git_log", status="error", output=output, error=output or "Git log failed.")
            return ToolResult(tool="git_log", status="success", output={"commits": output.splitlines()})
        except (OSError, FileNotFoundError, subprocess.TimeoutExpired) as err:
            return ToolResult(tool="git_log", status="error", output=None, error=str(err))
