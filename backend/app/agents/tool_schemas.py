from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReadFileInput(StrictToolModel):
    path: str = Field(description="Relative path of the project file to read.")
    line_start: int | None = Field(default=None, ge=1, description="1-based start line number to begin reading from.")
    line_count: int | None = Field(default=None, gt=0, description="Number of lines to read.")


class CreateFileInput(StrictToolModel):
    path: str = Field(description="Relative path of the new file to create.")
    content: str = Field(description="Complete source code content for the new file.")
    overwrite: bool = Field(default=False, description="Set true to overwrite if file already exists.")


class EditFileInput(StrictToolModel):
    path: str = Field(description="Relative path of the existing project file to modify.")
    proposed_content: str = Field(description="Complete replacement source code for the file.")
    original_content_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of the original content before edits, to detect concurrent/stale changes.",
    )


class PatchFileInput(StrictToolModel):
    path: str = Field(description="Relative path of the existing project file to patch.")
    search: str = Field(min_length=1, description="Exact existing text block to replace.")
    replace: str = Field(description="Replacement text block.")
    replace_all: bool = Field(default=False, description="Replace all occurrences if true; otherwise require unique match.")
    original_content_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of the original content before edits, to detect concurrent/stale changes.",
    )


class DeleteFileInput(StrictToolModel):
    path: str = Field(description="Relative path of the project file to delete.")
    original_content_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of the original file content to detect concurrent/stale changes.",
    )


class SearchFilesInput(StrictToolModel):
    query: str = Field(description="Search string or regex pattern.")
    is_regex: bool = Field(default=False, description="Set true if query is a regular expression.")
    file_pattern: str | None = Field(default=None, description="Optional path substring filter, e.g. 'src/' or '.ts'.")
    max_results: int = Field(default=50, ge=1, le=100, description="Maximum matches to return.")


class ListDirectoryInput(StrictToolModel):
    path: str = Field(default=".", description="Relative directory path to inspect.")
    depth: int = Field(default=2, ge=0, le=5, description="Directory traversal depth.")


class GitStatusInput(StrictToolModel):
    include_untracked: bool = Field(default=True, description="Include untracked files in status output.")


class GitDiffInput(StrictToolModel):
    path: str | None = Field(default=None, description="Optional relative file path to limit diff output.")
    staged: bool = Field(default=False, description="Show staged (--cached) diff instead of working tree diff.")


class GitLogInput(StrictToolModel):
    limit: int = Field(default=10, ge=1, le=50, description="Number of recent commits to display.")


# Allow-listed commands that Nova Desktop may execute after a native approval dialog.
ALLOWED_COMMAND_PREFIXES = (
    "pytest",
    "python -m pytest",
    "python -m unittest",
    "python -m py_compile",
    "python -m mypy",
    "python -m ruff",
    "python -m flake8",
    "npm test",
    "npm run test",
    "npm install",
    "npm run dev",
    "npm run build",
    "npm run lint",
    "npm run typecheck",
    "npx tsc",
    "npx vitest",
    "npx jest",
    "node --test",
    "cargo test",
    "cargo check",
    "go test",
    "git status",
    "git diff",
    "git log",
    "git branch",
    "git commit",
    "git show",
)

FORBIDDEN_SHELL_TOKENS = ("&&", "||", ";", "|", ">", "<", "`", "$(", "&", "%", "!", "^", "\0", "\n", "\r")


class RunCommandInput(StrictToolModel):
    command: str = Field(description="Command to execute. Must match an allow-listed prefix with no shell chaining.")
    timeout: int = Field(default=60, ge=5, le=180, description="Max seconds to wait for the command.")

    @field_validator("command")
    @classmethod
    def validate_no_shell_metacharacters(cls, value: str) -> str:
        if any(token in value for token in FORBIDDEN_SHELL_TOKENS):
            raise ValueError("Shell chaining, pipes, and redirections are not permitted in agent commands.")
        return value


class ToolCall(StrictToolModel):
    tool: Literal[
        "read_file",
        "create_file",
        "edit_file",
        "patch_file",
        "delete_file",
        "search_files",
        "list_directory",
        "run_command",
        "git_status",
        "git_diff",
        "git_log",
    ]
    parameters: dict[str, Any]


class ToolResult(BaseModel):
    tool: str
    status: Literal["success", "error", "approval_required"]
    output: Any
    error: str | None = None
    affected_paths: list[str] = Field(default_factory=list)


TOOL_DEFINITIONS = [
    {
        "name": "read_file",
        "description": "Read the content of a project file (including staged edits) within workspace boundaries.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path."},
                "line_start": {"type": "integer", "description": "Optional 1-based start line."},
                "line_count": {"type": "integer", "description": "Optional line count to read."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "create_file",
        "description": "Create or stage a new file with complete, production-ready content.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path for the new file."},
                "content": {"type": "string", "description": "Complete content of the file."},
                "overwrite": {"type": "boolean", "description": "Overwrite existing file if true."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "patch_file",
        "description": "Apply a targeted search-and-replace edit to an existing file without rewriting the whole file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to modify."},
                "search": {"type": "string", "description": "Exact existing text block to locate and replace."},
                "replace": {"type": "string", "description": "Replacement text block."},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences instead of requiring a unique match."},
                "original_content_hash": {"type": "string", "description": "Optional SHA-256 hash of original file."},
            },
            "required": ["path", "search", "replace"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace the full content of an existing project file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to modify."},
                "proposed_content": {"type": "string", "description": "Complete replacement content."},
                "original_content_hash": {"type": "string", "description": "Optional SHA-256 hash of original file."},
            },
            "required": ["path", "proposed_content"],
        },
    },
    {
        "name": "delete_file",
        "description": "Propose deleting a project file within workspace boundaries.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to delete."},
                "original_content_hash": {"type": "string", "description": "Optional SHA-256 hash of original file."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_files",
        "description": "Search source code files for a string or regex pattern.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text or pattern."},
                "is_regex": {"type": "boolean", "description": "True for regex search."},
                "file_pattern": {"type": "string", "description": "Optional file path filter."},
                "max_results": {"type": "integer", "description": "Max results to return."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_directory",
        "description": "Inspect files and subdirectories in the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative directory path."},
                "depth": {"type": "integer", "description": "Recursion depth (0 to 5)."},
            },
            "required": [],
        },
    },
    {
        "name": "run_command",
        "description": (
            "Request native user approval to run an allow-listed development command inside the selected workspace. "
            "Nova Desktop executes it only after approval. Use exact prefixes: pytest; python -m pytest, unittest, "
            "py_compile, mypy, ruff, or flake8; npm test, install, or run dev/test/build/lint/typecheck; "
            "npx tsc/vitest/jest; node --test; cargo test/check; go test; or git status/diff/log/show/branch/commit. "
            "Timeout must be between 5 and 180 seconds. Do not prepend another executable to these commands."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command to execute (allow-listed prefix required)."},
                "timeout": {"type": "integer", "description": "Timeout in seconds (5-180)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "git_status",
        "description": "Inspect Git branch and modified/untracked files in the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "include_untracked": {"type": "boolean", "description": "Include untracked files."},
            },
            "required": [],
        },
    },
    {
        "name": "git_diff",
        "description": "Inspect Git diff for the workspace or a specific file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Optional relative file path."},
                "staged": {"type": "boolean", "description": "Inspect staged changes if true."},
            },
            "required": [],
        },
    },
    {
        "name": "git_log",
        "description": "Inspect recent Git commit history in the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Number of commits (1-50)."},
            },
            "required": [],
        },
    },
]

# Keep the model-facing contract aligned with runtime validation. The hand-written
# descriptions above remain useful, but parameter constraints come from the same
# Pydantic models used by ToolRegistry.
TOOL_INPUT_MODELS: dict[str, type[StrictToolModel]] = {
    "read_file": ReadFileInput,
    "create_file": CreateFileInput,
    "edit_file": EditFileInput,
    "patch_file": PatchFileInput,
    "delete_file": DeleteFileInput,
    "search_files": SearchFilesInput,
    "list_directory": ListDirectoryInput,
    "run_command": RunCommandInput,
    "git_status": GitStatusInput,
    "git_diff": GitDiffInput,
    "git_log": GitLogInput,
}

for tool_definition in TOOL_DEFINITIONS:
    tool_definition["parameters"] = TOOL_INPUT_MODELS[tool_definition["name"]].model_json_schema()
