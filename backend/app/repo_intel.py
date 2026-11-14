"""Deterministic repository intelligence.

Builds a structural map of a project from bounded, already-sanitized file
contents supplied by the desktop shell: languages, symbols, import edges,
module hotspots, entry points and frameworks, plus a compact brief that can be
injected into local-model prompts.

No model calls and no filesystem access happen here, so the same input always
produces the same index and nothing beyond the supplied text is ever read.
"""

from __future__ import annotations

import ast
import posixpath
import re
from pathlib import PurePosixPath

MAX_INDEXED_FILES = 400
MAX_IMPORTS_PER_FILE = 40
MAX_SYMBOLS_PER_FILE = 40
MAX_BRIEF_CHARS = 6000
MAX_BRIEF_MODULES = 40
MAX_BRIEF_SYMBOLS = 12
MAX_ENTRY_POINTS = 10
MAX_HOTSPOTS = 10
MAX_SYMBOL_NAME_CHARS = 120

LANGUAGE_BY_SUFFIX = {
    ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cs": "csharp", ".css": "css",
    ".go": "go", ".h": "c", ".hpp": "cpp", ".html": "html", ".ini": "ini",
    ".java": "java", ".js": "javascript", ".jsx": "javascript", ".json": "json",
    ".md": "markdown", ".mjs": "javascript", ".cjs": "javascript", ".mod": "go",
    ".php": "php", ".py": "python", ".rb": "ruby", ".rs": "rust", ".sh": "shell",
    ".sql": "sql", ".toml": "toml", ".ts": "typescript", ".tsx": "typescript",
    ".txt": "text", ".vue": "vue", ".xml": "xml", ".yaml": "yaml", ".yml": "yaml",
}

SCRIPT_LANGUAGES = {"javascript", "typescript", "vue"}
GENERIC_LANGUAGES = {"go", "rust", "java", "csharp", "c", "cpp", "ruby", "php"}

# Files whose contents are not source code but still carry framework signals.
MANIFEST_NAMES = {
    "package.json", "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg",
    "cargo.toml", "go.mod", "pom.xml", "build.gradle", "docker-compose.yml",
    "docker-compose.yaml", "compose.yml", "compose.yaml",
}

ENTRY_POINT_NAMES = {
    "main.py", "app.py", "server.py", "manage.py", "launcher.py", "__main__.py",
    "wsgi.py", "asgi.py", "main.cjs", "main.mjs", "main.js", "main.ts",
    "main.tsx", "index.ts", "index.tsx", "index.js", "index.jsx",
}

# Framework signals are matched against import specifiers and manifest text only,
# so prose in README-style files cannot create false positives.
FRAMEWORK_SIGNATURES = {
    "fastapi": "fastapi",
    "flask": "flask",
    "django": "django",
    "sqlalchemy": "sqlalchemy",
    "pydantic": "pydantic",
    "uvicorn": "uvicorn",
    "pytest": "pytest",
    "react": "react",
    "vite": "vite",
    "electron": "electron",
    "next": "next",
    "express": "express",
    "tailwindcss": "tailwindcss",
    "prisma": "prisma",
}

SCRIPT_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue")

_SCRIPT_IMPORT_PATTERNS = (
    re.compile(r"""(?:^|[\s;])import\s+(?:[\w*{}\s,$]+\s+from\s+)?["']([^"']+)["']""", re.M),
    re.compile(r"""require\(\s*["']([^"']+)["']\s*\)"""),
    re.compile(r"""(?:^|\s)export\s+(?:\*|\{[^}]*\})\s+from\s+["']([^"']+)["']""", re.M),
)

_SCRIPT_SYMBOL_PATTERNS = (
    (re.compile(r"^[ \t]*export\s+(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", re.M), "class"),
    (re.compile(r"^[ \t]*export\s+default\s+(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)", re.M), "function"),
    (re.compile(r"^[ \t]*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)", re.M), "function"),
    (re.compile(r"^[ \t]*export\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)", re.M), "const"),
    (re.compile(r"^[ \t]*export\s+(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)", re.M), "type"),
    (re.compile(r"^[ \t]*(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(", re.M), "function"),
)

_GENERIC_SYMBOL_PATTERNS = (
    (re.compile(r"^[ \t]*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)", re.M), "function"),
    (re.compile(r"^[ \t]*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)", re.M), "function"),
    (re.compile(
        r"^[ \t]*(?:public|private|protected|internal)?\s*(?:static\s+)?(?:final\s+)?"
        r"(?:class|interface|enum|record|struct|trait)\s+([A-Za-z_]\w*)", re.M,
    ), "type"),
    (re.compile(r"^[ \t]*def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)", re.M), "function"),
)


def normalize_path(value: str) -> str:
    """Return a posix-style project-relative path, or an empty string if unusable."""
    cleaned = (value or "").replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or ":" in cleaned:
        return ""
    normalized = posixpath.normpath(cleaned)
    if normalized in {".", ".."} or normalized.startswith("../"):
        return ""
    return normalized


def language_for(path: str) -> str:
    return LANGUAGE_BY_SUFFIX.get(PurePosixPath(path).suffix.lower(), "other")


def _symbol(name: str, kind: str, line: int) -> dict:
    return {"name": name[:MAX_SYMBOL_NAME_CHARS], "kind": kind, "line": max(int(line), 0)}


def _line_of(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _dedupe(values: list[str], limit: int) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
        if len(seen) >= limit:
            break
    return seen


_PYTHON_FALLBACK_SYMBOLS = (
    (re.compile(r"^[ \t]*class\s+([A-Za-z_]\w*)", re.M), "class"),
    (re.compile(r"^[ \t]*(?:async\s+)?def\s+([A-Za-z_]\w*)", re.M), "function"),
)
_PYTHON_FALLBACK_IMPORTS = re.compile(
    r"^[ \t]*(?:from\s+([.\w]+)\s+import|import\s+([.\w]+))", re.M,
)


def _python_fallback_structure(content: str) -> tuple[list[dict], list[str]]:
    """Recover symbols and imports when source is truncated or cannot be parsed."""
    found = [
        (match.start(), _symbol(match.group(1), kind, _line_of(content, match.start())))
        for pattern, kind in _PYTHON_FALLBACK_SYMBOLS
        for match in pattern.finditer(content)
    ]
    found.sort(key=lambda item: item[0])
    symbols: list[dict] = []
    seen: set[str] = set()
    for _, symbol in found:
        if symbol["name"] in seen:
            continue
        seen.add(symbol["name"])
        symbols.append(symbol)
        if len(symbols) >= MAX_SYMBOLS_PER_FILE:
            break
    imports = [match.group(1) or match.group(2) for match in _PYTHON_FALLBACK_IMPORTS.finditer(content)]
    return symbols, imports


def _python_structure(content: str) -> tuple[list[dict], list[str]]:
    symbols: list[dict] = []
    imports: list[str] = []
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return _python_fallback_structure(content)

    def visit(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                if len(symbols) < MAX_SYMBOLS_PER_FILE:
                    symbols.append(_symbol(f"{prefix}{child.name}", "class", child.lineno))
                visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if len(symbols) < MAX_SYMBOLS_PER_FILE:
                    symbols.append(_symbol(f"{prefix}{child.name}", "method" if prefix else "function", child.lineno))
            elif isinstance(child, ast.Import):
                imports.extend(alias.name for alias in child.names)
            elif isinstance(child, ast.ImportFrom):
                imports.append("." * (child.level or 0) + (child.module or ""))
            else:
                visit(child, prefix)

    visit(tree)
    return symbols, imports


def _script_structure(content: str) -> tuple[list[dict], list[str]]:
    imports = [match.group(1) for pattern in _SCRIPT_IMPORT_PATTERNS for match in pattern.finditer(content)]
    found: list[tuple[int, dict]] = []
    for pattern, kind in _SCRIPT_SYMBOL_PATTERNS:
        for match in pattern.finditer(content):
            found.append((match.start(), _symbol(match.group(1), kind, _line_of(content, match.start()))))
    found.sort(key=lambda item: item[0])
    symbols: list[dict] = []
    seen: set[str] = set()
    for _, symbol in found:
        if symbol["name"] in seen:
            continue
        seen.add(symbol["name"])
        symbols.append(symbol)
        if len(symbols) >= MAX_SYMBOLS_PER_FILE:
            break
    return symbols, imports


def _generic_structure(content: str) -> tuple[list[dict], list[str]]:
    found: list[tuple[int, dict]] = []
    for pattern, kind in _GENERIC_SYMBOL_PATTERNS:
        for match in pattern.finditer(content):
            found.append((match.start(), _symbol(match.group(1), kind, _line_of(content, match.start()))))
    found.sort(key=lambda item: item[0])
    symbols: list[dict] = []
    seen: set[str] = set()
    for _, symbol in found:
        if symbol["name"] in seen:
            continue
        seen.add(symbol["name"])
        symbols.append(symbol)
        if len(symbols) >= MAX_SYMBOLS_PER_FILE:
            break
    return symbols, []


def extract_structure(path: str, language: str, content: str) -> tuple[list[dict], list[str]]:
    """Return (symbols, import specifiers) for one file."""
    if language == "python":
        symbols, imports = _python_structure(content)
    elif language in SCRIPT_LANGUAGES:
        symbols, imports = _script_structure(content)
    elif language in GENERIC_LANGUAGES:
        symbols, imports = _generic_structure(content)
    else:
        symbols, imports = [], []
    return symbols, _dedupe(imports, MAX_IMPORTS_PER_FILE)


def _resolve_script_import(specifier: str, source_path: str, known_paths: set[str]) -> str | None:
    if not specifier.startswith("."):
        return None
    directory = posixpath.dirname(source_path)
    target = posixpath.normpath(posixpath.join(directory, specifier))
    if target.startswith(".."):
        return None
    candidates = [target]
    candidates.extend(f"{target}{extension}" for extension in SCRIPT_EXTENSIONS)
    candidates.extend(f"{target}/index{extension}" for extension in SCRIPT_EXTENSIONS)
    for candidate in candidates:
        if candidate in known_paths:
            return candidate
    return None


def _resolve_python_import(specifier: str, source_path: str, known_paths: set[str]) -> str | None:
    level = len(specifier) - len(specifier.lstrip("."))
    module = specifier.lstrip(".")
    parts = [part for part in module.split(".") if part]
    if not parts:
        return None
    source_parts = list(PurePosixPath(source_path).parent.parts)
    if level:
        drop = level - 1
        if drop > len(source_parts):
            return None
        bases = [source_parts[: len(source_parts) - drop] if drop else source_parts]
    else:
        # Absolute imports resolve from the repository root first, then from each
        # ancestor directory so nested packages (backend/app importing app.models)
        # are still linked to their real files.
        bases = [[]] + [source_parts[:depth] for depth in range(len(source_parts), 0, -1)]
    for base in bases:
        target = "/".join(base + parts)
        for candidate in (f"{target}.py", f"{target}/__init__.py"):
            if candidate in known_paths:
                return candidate
    return None


def resolve_internal_import(specifier: str, source_path: str, language: str, known_paths: set[str]) -> str | None:
    """Resolve an import specifier to a project file path, or None when it is external."""
    if language == "python":
        return _resolve_python_import(specifier, source_path, known_paths)
    if language in SCRIPT_LANGUAGES:
        return _resolve_script_import(specifier, source_path, known_paths)
    return None


def _detect_frameworks(records: list[dict], manifest_text: str) -> list[str]:
    specifiers = " ".join(
        specifier.lower() for record in records for specifier in record["imports"]
    )
    haystack = f"{manifest_text.lower()} {specifiers}"
    detected = []
    for label, token in FRAMEWORK_SIGNATURES.items():
        if re.search(rf"(?<![a-z0-9_-]){re.escape(token)}(?![a-z0-9_-])", haystack):
            detected.append(label)
    return sorted(detected)


def _detect_entry_points(records: list[dict]) -> list[str]:
    entry_points = [
        record["path"] for record in records
        if PurePosixPath(record["path"]).name.lower() in ENTRY_POINT_NAMES
    ]
    return sorted(entry_points)[:MAX_ENTRY_POINTS]


def _build_brief(
    project_name: str,
    records: list[dict],
    languages: dict[str, int],
    frameworks: list[str],
    entry_points: list[str],
    hotspots: list[dict],
    total_lines: int,
    truncated: bool,
) -> str:
    heading = project_name or "the selected project"
    lines = [
        f"Repository: {heading} — {len(records)} indexed files, {total_lines} lines"
        f"{' (index truncated)' if truncated else ''}.",
        "Languages: " + ", ".join(f"{name} ({count})" for name, count in list(languages.items())[:8]) + ".",
    ]
    if frameworks:
        lines.append("Frameworks: " + ", ".join(frameworks) + ".")
    if entry_points:
        lines.append("Entry points: " + ", ".join(entry_points) + ".")
    if hotspots:
        lines.append(
            "Most-imported modules: "
            + ", ".join(f"{item['path']} (imported by {item['imported_by']})" for item in hotspots[:5])
            + "."
        )
    lines.append("Modules (highest fan-in first):")

    order = {item["path"]: index for index, item in enumerate(hotspots)}
    ranked = sorted(records, key=lambda record: (order.get(record["path"], len(hotspots)), record["path"]))
    brief = "\n".join(lines)
    for record in ranked[:MAX_BRIEF_MODULES]:
        imports = ", ".join(record["imports"][:6]) or "none"
        symbol_names = ", ".join(
            f"{symbol['name']}({symbol['kind']})" for symbol in record["symbols"][:MAX_BRIEF_SYMBOLS]
        )
        line_count = f"{record['lines']}+" if record["truncated"] else str(record["lines"])
        entry = (
            f"- {record['path']} [{record['language']}, {line_count} lines] "
            f"imports: {imports}"
        )
        if symbol_names:
            entry += f" | defines: {symbol_names}"
        if len(brief) + len(entry) + 1 > MAX_BRIEF_CHARS:
            brief += "\n- … additional modules omitted to stay within the prompt budget."
            break
        brief += f"\n{entry}"
    return brief[:MAX_BRIEF_CHARS]


def build_repository_index(files: list[dict], *, project_name: str = "") -> dict:
    """Index a bounded, sanitized file set into a structural repository map."""
    supplied = list(files or [])
    known_paths: set[str] = set()
    normalized: list[tuple[str, str]] = []
    normalized_files: dict[str, dict] = {}
    for file in supplied[:MAX_INDEXED_FILES]:
        path = normalize_path(file.get("path", ""))
        content = file.get("content") or ""
        if not path or not content or path in known_paths:
            continue
        known_paths.add(path)
        normalized.append((path, content))
        normalized_files[path] = file

    records: list[dict] = []
    languages: dict[str, int] = {}
    manifest_text_parts: list[str] = []
    total_lines = 0
    for path, content in normalized:
        file = normalized_files[path]
        language = language_for(path)
        languages[language] = languages.get(language, 0) + 1
        lines = content.count("\n") + 1
        total_lines += lines
        symbols, imports = extract_structure(path, language, content)
        if PurePosixPath(path).name.lower() in MANIFEST_NAMES:
            manifest_text_parts.append(content[:4000])
        records.append({
            "path": path,
            "language": language,
            "lines": lines,
            "truncated": bool(file.get("truncated")),
            "symbols": symbols,
            "imports": imports,
            "internal_dependencies": [],
        })

    edges: list[list[str]] = []
    imported_by: dict[str, int] = {}
    for record in records:
        dependencies: list[str] = []
        for specifier in record["imports"]:
            target = resolve_internal_import(specifier, record["path"], record["language"], known_paths)
            if target and target != record["path"] and target not in dependencies:
                dependencies.append(target)
        record["internal_dependencies"] = dependencies
        for target in dependencies:
            edges.append([record["path"], target])
            imported_by[target] = imported_by.get(target, 0) + 1

    hotspots = [
        {"path": path, "imported_by": count}
        for path, count in sorted(imported_by.items(), key=lambda item: (-item[1], item[0]))[:MAX_HOTSPOTS]
    ]
    sorted_languages = dict(sorted(languages.items(), key=lambda item: (-item[1], item[0])))
    frameworks = _detect_frameworks(records, " ".join(manifest_text_parts))
    entry_points = _detect_entry_points(records)
    truncated = len(supplied) > MAX_INDEXED_FILES

    return {
        "project_name": project_name,
        "file_count": len(supplied),
        "indexed_files": len(records),
        "total_lines": total_lines,
        "languages": sorted_languages,
        "frameworks": frameworks,
        "entry_points": entry_points,
        "files": records,
        "edges": edges,
        "hotspots": hotspots,
        "brief": _build_brief(
            project_name, records, sorted_languages, frameworks, entry_points, hotspots, total_lines, truncated,
        ),
        "truncated": truncated,
    }
