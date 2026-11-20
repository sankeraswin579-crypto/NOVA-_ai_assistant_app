from typing import Any, Literal
from pydantic import BaseModel, Field


class ReadFileInput(BaseModel):
    path: str = Field(description="Relative path of the project file to read.")
    line_start: int | None = Field(default=None, description="1-based start line number to begin reading from.")
    line_count: int | None = Field(default=None, description="Number of lines to read.")


class CreateFileInput(BaseModel):
    path: str = Field(description="Relative path of the new file to create.")
    content: str = Field(description="Complete source code content for the new file.")
    overwrite: bool = Field(default=False, description="Set true to overwrite if file already exists.")


class EditFileInput(BaseModel):
    path: str = Field(description="Relative path of the existing project file to modify.")
    proposed_content: str = Field(description="Complete replacement source code for the file.")
    original_content_hash: str | None = Field(
        default=None,
        description="SHA-256 hash of the original content before edits, to detect concurrent/stale changes."
    )


class SearchFilesInput(BaseModel):
    query: str = Field(description="Search string or regex pattern.")
    is_regex: bool = Field(default=False, description="Set true if query is a regular expression.")
    file_pattern: str | None = Field(default=None, description="Optional path substring filter, e.g. 'src/' or '.ts'.")
    max_results: int = Field(default=50, ge=1, le=100, description="Maximum matches to return.")


class ListDirectoryInput(BaseModel):
    path: str = Field(default=".", description="Relative directory path to inspect.")
    depth: int = Field(default=2, ge=0, le=5, description="Directory traversal depth.")


# Allow-listed command prefixes the agent may execute
ALLOWED_COMMAND_PREFIXES = (
    "pytest", "python -m pytest", "npm test", "npm run test",
    "npm run build", "npm run lint", "python -m mypy",
    "python -m ruff", "npx tsc", "python -m flake8",
)


class RunCommandInput(BaseModel):
    command: str = Field(description="Shell command to execute. Must match an allow-listed prefix.")
    timeout: int = Field(default=30, ge=5, le=120, description="Max seconds to wait for the command.")


class ToolCall(BaseModel):
    tool: Literal["read_file", "create_file", "edit_file", "search_files", "list_directory", "run_command"]
    parameters: dict[str, Any]


class ToolResult(BaseModel):
    tool: str
    status: Literal["success", "error"]
    output: Any
    error: str | None = None
    affected_paths: list[str] = Field(default_factory=list)


TOOL_DEFINITIONS = [
    {
        "name": "read_file",
        "description": "Read the content of a project file within workspace boundaries.",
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
        "description": "Propose creating a new file with specified content.",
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
        "name": "edit_file",
        "description": "Propose modifying an existing project file with complete replacement content.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to modify."},
                "proposed_content": {"type": "string", "description": "Complete replacement content."},
                "original_content_hash": {"type": "string", "description": "SHA-256 hash of original file."},
            },
            "required": ["path", "proposed_content"],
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
            "Execute a sandboxed terminal command inside the workspace to run tests, linters, or build checks. "
            "Only allow-listed commands are permitted: pytest, npm test, npm run build, npm run lint, mypy, ruff, tsc, flake8."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command to execute (allow-listed prefix required)."},
                "timeout": {"type": "integer", "description": "Timeout in seconds (5-120)."},
            },
            "required": ["command"],
        },
    },
]
