import os
from pathlib import Path, PurePosixPath
import re
from typing import Any

from app.assistant import _contains_sensitive_project_value, _SENSITIVE_PROJECT_VALUE_PATTERNS

# Ignored directories strictly excluded from workspace operations
IGNORED_DIRECTORIES = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "build", "coverage", "dist",
    "node_modules", "out", "target", "vendor", "__pycache__", ".pytest_cache",
    ".cache", ".next", ".nuxt", ".turbo", ".idea", ".vscode", ".gradle", ".cargo",
    "bin", "obj", ".codex-build", ".codex-finalizer",
}

# Supported file extensions for coding tools
ALLOWED_EXTENSIONS = {
    ".c", ".cc", ".cpp", ".cs", ".css", ".go", ".h", ".hpp", ".html", ".java",
    ".ini", ".js", ".jsx", ".json", ".md", ".mod", ".mjs", ".py", ".rs", ".sh",
    ".sql", ".toml", ".ts", ".tsx", ".txt", ".vue", ".xml", ".yaml", ".yml",
    ".cjs", ".mts", ".cts", ".svelte", ".astro", ".graphql", ".gql", ".prisma",
    ".proto", ".swift", ".kt", ".kts", ".rb", ".php", ".dart", ".scala", ".zig",
    ".lua", ".bash", ".zsh", ".ps1", ".bat", ".cmd", ".less", ".scss", ".sass",
    ".svg", ".dockerfile",
}

ALLOWED_EXACT_FILENAMES = {
    "dockerfile", "makefile", "rakefile", "gemfile", "procfile", "license",
}

SENSITIVE_NAME_PATTERN = re.compile(
    r"(secret|credential|token|password|private[._ -]?key|\.pem$|\.p12$|\.pfx$)",
    re.IGNORECASE,
)


class WorkspaceSecurityError(RuntimeError):
    """Raised when an operation violates workspace boundaries or security policies."""
    pass


def sanitize_text_content(content: str) -> tuple[str, bool]:
    """Scrub sensitive patterns and report if any sensitive data was present."""
    has_sensitive = _contains_sensitive_project_value(content)
    sanitized = content
    for pattern in _SENSITIVE_PROJECT_VALUE_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized, has_sensitive


def is_allowed_relative_path(relative_path: str) -> bool:
    """Validate that path contains no sensitive directory or filename patterns."""
    normalized = relative_path.replace("\\", "/").strip("/")
    parts = normalized.split("/")

    # Check directory segments
    for part in parts[:-1]:
        part_lower = part.lower()
        if (
            part_lower in IGNORED_DIRECTORIES
            or part_lower.startswith(".env")
            or SENSITIVE_NAME_PATTERN.search(part)
        ):
            return False

    filename = parts[-1].lower() if parts else ""
    if not filename:
        return False

    # Block .env files except safe example/template files
    if filename.startswith(".env"):
        if not (filename.endswith(".example") or filename.endswith(".sample") or filename.endswith(".template")):
            return False

    # Block lockfiles and sensitive filenames
    if SENSITIVE_NAME_PATTERN.search(filename):
        return False
    if re.search(r"(^|[-.])(lock|lockfile)([-.]|$)", filename, re.IGNORECASE):
        return False

    # Check extension or exact filename
    ext = Path(filename).suffix.lower()
    return ext in ALLOWED_EXTENSIONS or filename in ALLOWED_EXACT_FILENAMES


def resolve_safe_workspace_path(workspace_root: str, relative_path: str, allow_create: bool = False) -> Path:
    """
    Resolve and validate a path inside workspace_root:
    - Rejects path traversal (..)
    - Rejects absolute paths or Windows drive letters
    - Validates no symlinks traverse outside the workspace
    - Enforces workspace boundary containment
    """
    if not workspace_root or not relative_path:
        raise WorkspaceSecurityError("Workspace root and relative path must be specified.")

    norm_rel = relative_path.replace("\\", "/").strip()
    if not norm_rel or norm_rel == ".":
        raise WorkspaceSecurityError("Invalid relative file path.")

    # Traversal & drive separation guards
    posix_path = PurePosixPath(norm_rel)
    if posix_path.is_absolute() or ":" in norm_rel or ".." in posix_path.parts:
        raise WorkspaceSecurityError("Path traversal or absolute paths are strictly prohibited.")

    if not is_allowed_relative_path(norm_rel):
        raise WorkspaceSecurityError(f"Access to file or folder '{norm_rel}' is forbidden by workspace policy.")

    root_path = Path(workspace_root).resolve()
    target_path = (root_path / norm_rel).resolve()

    try:
        # Check containment
        target_path.relative_to(root_path)
    except ValueError:
        raise WorkspaceSecurityError("Target path escapes the designated workspace directory.")

    # Check for symlinks along the existing path components
    current = root_path
    for segment in posix_path.parts:
        current = current / segment
        if current.exists() and current.is_symlink():
            raise WorkspaceSecurityError(f"Symbolic link detected in path: '{segment}'. Symlinks are not permitted.")

    if not allow_create and not target_path.exists():
        raise FileNotFoundError(f"File '{norm_rel}' does not exist in workspace.")

    return target_path


def resolve_safe_workspace_directory(workspace_root: str, relative_path: str) -> Path:
    """Resolve a directory path using directory rules, not source-file extensions."""
    if not workspace_root or not relative_path:
        raise WorkspaceSecurityError("Workspace root and relative directory must be specified.")

    norm_rel = relative_path.replace("\\", "/").strip()
    posix_path = PurePosixPath(norm_rel)
    if posix_path.is_absolute() or ":" in norm_rel or ".." in posix_path.parts:
        raise WorkspaceSecurityError("Path traversal or absolute paths are strictly prohibited.")

    root_path = Path(workspace_root).resolve()
    if norm_rel in ("", "."):
        target_path = root_path
        parts: tuple[str, ...] = ()
    else:
        parts = posix_path.parts
        if any(
            part.lower() in IGNORED_DIRECTORIES
            or part.lower().startswith(".env")
            or SENSITIVE_NAME_PATTERN.search(part)
            for part in parts
        ):
            raise WorkspaceSecurityError(f"Access to directory '{norm_rel}' is forbidden by workspace policy.")
        target_path = (root_path.joinpath(*parts)).resolve()

    try:
        target_path.relative_to(root_path)
    except ValueError as error:
        raise WorkspaceSecurityError("Target directory escapes the designated workspace.") from error

    current = root_path
    for segment in parts:
        current = current / segment
        if current.exists() and current.is_symlink():
            raise WorkspaceSecurityError(f"Symbolic link detected in path: '{segment}'. Symlinks are not permitted.")

    if not target_path.exists():
        raise FileNotFoundError(f"Directory '{norm_rel}' does not exist in workspace.")
    if not target_path.is_dir():
        raise WorkspaceSecurityError(f"Path '{norm_rel}' is not a directory.")
    return target_path


def read_workspace_file(
    workspace_root: str,
    relative_path: str,
    line_start: int | None = None,
    line_count: int | None = None,
    max_bytes: int = 500_000,
) -> dict[str, Any]:
    """Safely read a file within workspace boundaries."""
    target_path = resolve_safe_workspace_path(workspace_root, relative_path, allow_create=False)

    if not target_path.is_file():
        raise WorkspaceSecurityError(f"Path '{relative_path}' is not a regular file.")

    size = target_path.stat().st_size
    if size > max_bytes:
        raise WorkspaceSecurityError(f"File '{relative_path}' ({size} bytes) exceeds the maximum allowed size ({max_bytes} bytes).")

    with open(target_path, "r", encoding="utf-8", errors="replace") as f:
        raw_content = f.read()

    sanitized_content, contains_sensitive = sanitize_text_content(raw_content)
    lines = sanitized_content.splitlines(keepends=True)
    total_lines = len(lines)

    start = max(1, line_start) if line_start else 1
    count = line_count if line_count is not None else total_lines

    # 1-based indexing
    sliced_lines = lines[start - 1 : start - 1 + count]
    final_content = "".join(sliced_lines)
    truncated = len(sliced_lines) < total_lines

    return {
        "path": relative_path.replace("\\", "/"),
        "content": final_content,
        "total_lines": total_lines,
        "line_start": start,
        "line_count": len(sliced_lines),
        "truncated": truncated,
        "contains_sensitive_data": contains_sensitive,
    }


def list_workspace_directory(
    workspace_root: str,
    relative_path: str = ".",
    depth: int = 2,
    max_entries: int = 500,
) -> dict[str, Any]:
    """Safely list files and subdirectories respecting depth limits and ignore rules."""
    root_path = Path(workspace_root).resolve()
    target_dir = resolve_safe_workspace_directory(workspace_root, relative_path)

    entries = []

    def scan(current_dir: Path, current_depth: int):
        if current_depth > depth or len(entries) >= max_entries:
            return

        try:
            items = sorted(list(current_dir.iterdir()), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            return

        for item in items:
            if len(entries) >= max_entries:
                break
            try:
                rel = item.relative_to(root_path).as_posix()
            except ValueError:
                continue

            name = item.name.lower()
            if item.is_dir():
                if name in IGNORED_DIRECTORIES or name.startswith(".env") or SENSITIVE_NAME_PATTERN.search(name):
                    continue
                entries.append({"path": rel, "type": "directory", "name": item.name})
                scan(item, current_depth + 1)
            elif item.is_file():
                if is_allowed_relative_path(rel):
                    entries.append({
                        "path": rel,
                        "type": "file",
                        "name": item.name,
                        "size": item.stat().st_size,
                    })

    scan(target_dir, 0)
    return {
        "root": relative_path.replace("\\", "/"),
        "total_entries": len(entries),
        "entries": entries,
    }


def search_workspace_files(
    workspace_root: str,
    query: str,
    is_regex: bool = False,
    file_pattern: str | None = None,
    max_results: int = 50,
) -> dict[str, Any]:
    """Search for content across allowed workspace files."""
    if not query or not query.strip():
        return {"query": query, "total_matches": 0, "results": []}

    try:
        if is_regex:
            pattern = re.compile(query, re.IGNORECASE)
        else:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"Invalid search pattern: {e}")

    results = []
    root_path = Path(workspace_root).resolve()

    for current_root, dirs, files in os.walk(root_path):
        # Exclude ignored dirs in-place
        dirs[:] = [d for d in dirs if d.lower() not in IGNORED_DIRECTORIES and not d.lower().startswith(".env") and not SENSITIVE_NAME_PATTERN.search(d)]

        for file in sorted(files):
            full_path = Path(current_root) / file
            try:
                rel_path = full_path.relative_to(root_path).as_posix()
            except ValueError:
                continue

            if not is_allowed_relative_path(rel_path):
                continue

            if file_pattern and file_pattern.lower() not in rel_path.lower():
                continue

            try:
                if full_path.stat().st_size > 200_000:
                    continue
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except (OSError, UnicodeError):
                continue

            content, _ = sanitize_text_content(content)
            lines = content.splitlines()

            for i, line in enumerate(lines):
                match = pattern.search(line)
                if match:
                    line_num = i + 1
                    col = match.start() + 1
                    start_ctx = max(0, i - 1)
                    end_ctx = min(len(lines), i + 2)
                    snippet = "\n".join(lines[start_ctx:end_ctx])

                    results.append({
                        "path": rel_path,
                        "line": line_num,
                        "column": col,
                        "line_content": line.strip(),
                        "snippet": snippet,
                    })

                    if len(results) >= max_results:
                        return {"query": query, "total_matches": len(results), "results": results}


def find_workspace_files(
    workspace_root: str,
    pattern: str,
    relative_path: str = ".",
    max_results: int = 100,
) -> dict[str, Any]:
    """Find workspace files matching a filename or path glob/substring pattern."""
    import fnmatch

    query = (pattern or "").strip()
    if not query:
        return {"pattern": pattern, "total_matches": 0, "files": []}

    root_path = Path(workspace_root).resolve()
    start_dir = resolve_safe_workspace_directory(workspace_root, relative_path)
    has_glob = any(ch in query for ch in ("*", "?", "["))
    lower_query = query.lower()
    matches: list[dict[str, Any]] = []

    for current_root, dirs, files in os.walk(start_dir):
        dirs[:] = sorted(
            d for d in dirs
            if d.lower() not in IGNORED_DIRECTORIES
            and not d.lower().startswith(".env")
            and not SENSITIVE_NAME_PATTERN.search(d)
        )
        for file in sorted(files):
            full_path = Path(current_root) / file
            try:
                rel_path = full_path.relative_to(root_path).as_posix()
            except ValueError:
                continue
            if not is_allowed_relative_path(rel_path):
                continue
            rel_lower = rel_path.lower()
            name_lower = file.lower()
            matched = (
                fnmatch.fnmatch(rel_lower, lower_query) or fnmatch.fnmatch(name_lower, lower_query)
                if has_glob
                else lower_query in rel_lower
            )
            if matched:
                matches.append({
                    "path": rel_path,
                    "name": file,
                    "size": full_path.stat().st_size,
                })
                if len(matches) >= max_results:
                    return {"pattern": query, "total_matches": len(matches), "files": matches}

    return {"pattern": query, "total_matches": len(matches), "files": matches}

    return {"query": query, "total_matches": len(results), "results": results}


def find_workspace_files(
    workspace_root: str,
    pattern: str,
    relative_path: str = ".",
    max_results: int = 100,
) -> dict[str, Any]:
    """Find workspace files matching a filename or path glob/substring pattern."""
    import fnmatch

    query = (pattern or "").strip()
    if not query:
        return {"pattern": pattern, "total_matches": 0, "files": []}

    root_path = Path(workspace_root).resolve()
    start_dir = resolve_safe_workspace_directory(workspace_root, relative_path)
    has_glob = any(ch in query for ch in ("*", "?", "["))
    lower_query = query.lower()
    matches: list[dict[str, Any]] = []

    for current_root, dirs, files in os.walk(start_dir):
        dirs[:] = sorted(
            d for d in dirs
            if d.lower() not in IGNORED_DIRECTORIES
            and not d.lower().startswith(".env")
            and not SENSITIVE_NAME_PATTERN.search(d)
        )
        for file in sorted(files):
            full_path = Path(current_root) / file
            try:
                rel_path = full_path.relative_to(root_path).as_posix()
            except ValueError:
                continue
            if not is_allowed_relative_path(rel_path):
                continue
            rel_lower = rel_path.lower()
            name_lower = file.lower()
            matched = (
                fnmatch.fnmatch(rel_lower, lower_query) or fnmatch.fnmatch(name_lower, lower_query)
                if has_glob
                else lower_query in rel_lower
            )
            if matched:
                matches.append({
                    "path": rel_path,
                    "name": file,
                    "size": full_path.stat().st_size,
                })
                if len(matches) >= max_results:
                    return {"pattern": query, "total_matches": len(matches), "files": matches}

    return {"pattern": query, "total_matches": len(matches), "files": matches}
